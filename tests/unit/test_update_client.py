"""Unit and loopback end-to-end tests for ``silvasonic_update`` (ADR-0044 §6, up2).

Covers D1-D6, R1-R10, and R12 completely offline without a Raspberry Pi:
injectable clock, loopback HTTP server with real ``update_channel.py`` tree,
throwaway CA, small images, NetworkManager metered probe, and fake-partition
``SlotSwitcher``.
"""

from __future__ import annotations

import base64
import datetime as dt
import fcntl
import hashlib
import http.client
import http.server
import json
import os
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_LIB = ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
SCRIPTS_DIR = ROOT / "scripts"
for _p in (SLOT_LIB, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from silvasonic_slot import state as slot_state  # noqa: E402
from silvasonic_update import apply as upd_apply  # noqa: E402
from silvasonic_update import cli as upd_cli  # noqa: E402
from silvasonic_update import config as upd_config  # noqa: E402
from silvasonic_update import fetch as upd_fetch  # noqa: E402
from silvasonic_update import judge as upd_judge  # noqa: E402
from silvasonic_update import state as upd_state  # noqa: E402

from tests.unit.test_slot_switcher import _make_harness  # noqa: E402


def _make_pki(out: Path, *, signer_days: int = 730) -> dict[str, Path]:
    import signing_ca

    root_dir = out / "root"
    signer_dir = out / "signer"
    keyring = out / "slot-keyring.pem"
    signing_ca._create_root_for_tests(root_dir, days=7300)
    signing_ca.issue_signer(root_dir, signer_dir, days=signer_days)
    signing_ca.update_keyring([root_dir / "root.cert.pem"], keyring)
    return {
        "root_dir": root_dir,
        "key": signer_dir / "signer.key.pem",
        "cert": signer_dir / "signer.cert.pem",
        "keyring": keyring,
    }


def _make_ext4_root_with_models(work: Path, release_models: list[dict[str, Any]]) -> Path:
    root_tree = work / "root-tree"
    mf_path = root_tree / "opt" / "silvasonic" / "current" / "manifest.json"
    mf_path.parent.mkdir(parents=True, exist_ok=True)
    mf_path.write_text(
        json.dumps(
            {
                "contract_version": 1,
                "version": "0.14.0",
                "commit": "a" * 40,
                "built_at": "2026-12-29T12:00:00Z",
                "target_arch": "aarch64",
                "contracts": {"slot-bundle": "1.1.0"},
                "artifacts": [
                    {
                        "path": "bin/silvasonic-recorder",
                        "kind": "binary",
                        "size_bytes": 1,
                        "sha256": "0" * 64,
                    }
                ],
                "models": release_models,
            }
        ),
        encoding="utf-8",
    )
    img = work / "root.img"
    subprocess.run(
        ["mke2fs", "-q", "-t", "ext4", "-d", str(root_tree), str(img), "2M"],
        check=True,
        capture_output=True,
    )
    return img


def _build_signed_bundle(
    work: Path,
    *,
    release: str,
    key: Path,
    cert: Path,
    platform: str = "rpi5-arm64",
    schema_head: int = 9,
    boot_bytes: bytes = b"BOOT-UP2-" * 512,
    root_bytes: bytes | None = None,
    release_models: list[dict[str, Any]] | None = None,
) -> Path:
    import build_slot_bundle

    work.mkdir(parents=True, exist_ok=True)
    boot_img = work / "boot.img"
    boot_img.write_bytes(boot_bytes)
    if release_models:
        root_img = _make_ext4_root_with_models(work, release_models)
        bundle_models = [
            {
                "id": m["id"],
                "path": m["path"],
                "sha256": m["sha256"],
                "size_bytes": m["size_bytes"],
            }
            for m in release_models
        ]
        models_json = work / "models.json"
        models_json.write_text(json.dumps(bundle_models), encoding="utf-8")
    else:
        root_img = work / "root.img"
        root_img.write_bytes(root_bytes if root_bytes is not None else (b"ROOT-UP2-" * 1024))
        models_json = None

    out = work / f"silvasonic-{release}.slot.tar"
    build_slot_bundle.build_slot_bundle(
        boot_image=boot_img,
        root_image=root_img,
        release=release,
        platform=platform,
        schema_head=schema_head,
        key_path=key,
        cert_path=cert,
        output_path=out,
        models_path=models_json,
    )
    return out


class _LoopbackUpdateServer:
    """In-process loopback HTTP server with Range support and fault injection for R1/R4/R12."""

    def __init__(self, tree_dir: Path) -> None:
        self.tree_dir = tree_dir
        self.requests: list[dict[str, Any]] = []
        self.truncate_bundle_at: int | None = None
        self.extra_bundle_bytes: bytes = b""
        self.redirect_to: str | None = None
        self.oversize_channel_bytes: int | None = None
        self.fail_status: int | None = None
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> _LoopbackUpdateServer:
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parent.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parent.redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", parent.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parent.oversize_channel_bytes is not None and self.path.endswith(".json"):
                    body = b"x" * parent.oversize_channel_bytes
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                rel = self.path.lstrip("/")
                target = (parent.tree_dir / rel).resolve()
                if not target.is_relative_to(parent.tree_dir.resolve()) or not target.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                data = target.read_bytes()
                is_bundle = "/bundles/" in self.path
                if is_bundle and parent.extra_bundle_bytes:
                    # Send more bytes than declared/signed!
                    body = data + parent.extra_bundle_bytes
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng.removeprefix("bytes=")
                    start_s, end_s = spec.split("-", 1)
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, len(data) - 1)
                    chunk = data[start : end + 1]
                    if is_bundle and parent.truncate_bundle_at is not None:
                        cut = max(0, parent.truncate_bundle_at - start)
                        chunk = chunk[:cut]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                chunk = data
                if is_bundle and parent.truncate_bundle_at is not None:
                    chunk = data[: parent.truncate_bundle_at]
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

        class _TCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._server = _TCPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _setup_station(
    tmp_path: Path,
    *,
    pki: dict[str, Path],
    base_url: str,
    mode: str = "auto",
    channel: str = "stable",
    group: str = "default",
    window: str = "11:00-14:00",
    timezone: str = "UTC",
    station_id: str = "01960000-0000-7000-8000-000000000001",
    running_release: str = "0.13.0+11111111",
    rate_limit_kib: int = 4096,
) -> dict[str, Any]:
    h = _make_harness(tmp_path / "station", running_release=running_release)
    # Grow synthetic root partitions to 4 MiB so ext4 root images with model manifests fit.
    for part_name in ("root-a", "root-b"):
        h.partitions[part_name].write_bytes(b"\x00" * (4 * 1024 * 1024))
    # Replace harness keyring/key/cert with our CA-issued PKI.
    h.keyring_path.write_bytes(pki["keyring"].read_bytes())
    h.key_path = pki["key"]
    h.cert_path = pki["cert"]

    spool_dir = h.data_dir / "update-spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    upd_run_dir = tmp_path / "run-update"
    upd_run_dir.mkdir(parents=True, exist_ok=True)

    update_env = h.identity_dir / "update.env"
    update_env.write_text(
        f"SILVASONIC_UPDATE_URL={base_url}\n"
        f"SILVASONIC_UPDATE_CHANNEL={channel}\n"
        f"SILVASONIC_UPDATE_GROUP={group}\n"
        f"SILVASONIC_UPDATE_MODE={mode}\n"
        f"SILVASONIC_UPDATE_WINDOW={window}\n"
        f"SILVASONIC_UPDATE_TIMEZONE={timezone}\n"
        f"SILVASONIC_UPDATE_RATE_LIMIT_KIB={rate_limit_kib}\n",
        encoding="utf-8",
    )
    station_id_path = h.identity_dir / "station-id"
    station_id_path.write_text(f"{station_id}\n", encoding="utf-8")

    return {
        "harness": h,
        "spool_dir": spool_dir,
        "upd_run_dir": upd_run_dir,
        "update_env": update_env,
        "station_id_path": station_id_path,
        "running_release": running_release,
    }


@pytest.mark.unit
class TestUpdateConfigAndJudge:
    """D5, R1, R2, R6: config defaults, URL safety, rollout vectors, window, and judge rules."""

    def test_d5_missing_or_unknown_mode_defaults_to_manual(self, tmp_path: Path) -> None:
        cfg_missing = upd_config.load_update_config(
            update_env_path=tmp_path / "nope.env",
            station_id_path=tmp_path / "nope-id",
        )
        assert cfg_missing.mode == "manual"

        env_bad = tmp_path / "update.env"
        env_bad.write_text("SILVASONIC_UPDATE_MODE=turbo\n", encoding="utf-8")
        cfg_bad = upd_config.load_update_config(
            update_env_path=env_bad, station_id_path=tmp_path / "nope-id"
        )
        assert cfg_bad.mode == "manual"

    def test_r1_url_validation_https_loopback_and_no_credentials(self) -> None:
        ok_https, err1 = upd_config.validate_update_url("https://updates.example.invalid/repo/")
        assert ok_https == "https://updates.example.invalid/repo" and err1 is None

        ok_loop, err2 = upd_config.validate_update_url("http://127.0.0.1:8080")
        assert ok_loop == "http://127.0.0.1:8080" and err2 is None

        bad_http, _ = upd_config.validate_update_url("http://updates.example.invalid")
        assert bad_http is None

        bad_creds, _ = upd_config.validate_update_url("https://user:secret@updates.example.invalid")
        assert bad_creds is None

    def test_r6_window_normal_midnight_20min_margin_and_invalid(self) -> None:
        # Normal window 11:00-14:00 UTC.
        inside = upd_config.evaluate_window(
            "11:00-14:00", "UTC", dt.datetime(2027, 1, 5, 13, 39, tzinfo=dt.UTC)
        )
        assert inside.in_window is True and inside.invalid is False

        # Only 19 minutes left (< 20 min) -> NOT in window!
        too_late = upd_config.evaluate_window(
            "11:00-14:00", "UTC", dt.datetime(2027, 1, 5, 13, 41, tzinfo=dt.UTC)
        )
        assert too_late.in_window is False and too_late.invalid is False
        assert too_late.next_window_utc == dt.datetime(2027, 1, 6, 11, 0, tzinfo=dt.UTC)

        # Midnight crossing window 22:00-02:00 in Europe/Berlin (UTC+1 in January).
        # 22:30 Berlin = 21:30 UTC -> in window!
        mid1 = upd_config.evaluate_window(
            "22:00-02:00", "Europe/Berlin", dt.datetime(2027, 1, 5, 21, 30, tzinfo=dt.UTC)
        )
        assert mid1.in_window is True

        # 01:30 Berlin = 00:30 UTC -> 30 min left -> in window!
        mid2 = upd_config.evaluate_window(
            "22:00-02:00", "Europe/Berlin", dt.datetime(2027, 1, 6, 0, 30, tzinfo=dt.UTC)
        )
        assert mid2.in_window is True

        # 01:45 Berlin = 00:45 UTC -> 15 min left (< 20 min) -> outside!
        mid3 = upd_config.evaluate_window(
            "22:00-02:00", "Europe/Berlin", dt.datetime(2027, 1, 6, 0, 45, tzinfo=dt.UTC)
        )
        assert mid3.in_window is False

        # Invalid window and invalid timezone -> never (invalid=True, next_window=None).
        for bad_w, bad_tz in (
            ("not-a-window", "UTC"),
            ("25:00-26:00", "UTC"),
            ("12:00-12:00", "UTC"),
            ("12:00-12:10", "UTC"),
            ("11:00-14:00", "Mars/Olympus"),
        ):
            ev = upd_config.evaluate_window(
                bad_w, bad_tz, dt.datetime(2027, 1, 5, 12, 0, tzinfo=dt.UTC)
            )
            assert ev.in_window is False and ev.invalid is True and ev.next_window_utc is None

    def test_r2_rollout_vectors_match_contract_verbatim(self) -> None:
        vectors_path = ROOT / "contracts" / "update-channel" / "examples" / "rollout_vectors.json"
        data = json.loads(vectors_path.read_text(encoding="utf-8"))

        for vec in data["bucket_vectors"]:
            got = upd_judge.rollout_bucket(vec["station_id"], vec["release"])
            assert got == vec["expected_bucket"], vec["name"]

        for vec in data["wave_vectors"]:
            rollout = upd_judge.ParsedChannelRollout(
                groups=tuple(vec["groups"]),
                percent=vec["percent"],
                paused=vec["paused"],
            )
            got_in = upd_judge.station_in_wave(
                vec["station_id"],
                vec["release"],
                rollout,
                station_group=vec["station_group"],
            )
            assert got_in is vec["expected_in_wave"], vec["name"]

    def test_r2_high_sequence_with_fault_never_moves_persisted_sequence(
        self, tmp_path: Path
    ) -> None:
        """R2: a high-sequence file with another fault never advances highest_sequence."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)

        def _sign_payload(doc: dict[str, Any]) -> bytes:
            p_bytes = (json.dumps(doc) + "\n").encode("utf-8")
            sig = update_channel._sign_cms_bytes(
                p_bytes, key_path=pki["key"], cert_path=pki["cert"]
            )
            return json.dumps(
                {
                    "payload": base64.b64encode(p_bytes).decode("ascii"),
                    "signature": base64.b64encode(sig).decode("ascii"),
                }
            ).encode("utf-8")

        base_payload: dict[str, Any] = {
            "contract_version": 1,
            "kind": "silvasonic-update-channel",
            "platform": "rpi5-arm64",
            "channel": "stable",
            "sequence": 500,
            "published_at": (now - dt.timedelta(days=20)).isoformat().replace("+00:00", "Z"),
            "expires_at": (now + dt.timedelta(days=10)).isoformat().replace("+00:00", "Z"),
            "release": "0.14.0+11111111",
            "schema_head": 9,
            "bundle": {"path": "bundles/b.slot.tar", "size_bytes": 100, "sha256": "a" * 64},
            "rollout": {"groups": [], "percent": 100, "paused": False},
        }

        # Fault 1: sequence > 9007199254740991 -> refused, document_accepted=False.
        too_big = _sign_payload({**base_payload, "sequence": 9_007_199_254_740_992})
        r_big = upd_judge.judge_channel(
            too_big,
            keyring_path=pki["keyring"],
            expected_platform="rpi5-arm64",
            expected_channel="stable",
            running_release="0.13.0+11111111",
            station_id="01960000-0000-7000-8000-000000000001",
            station_group="default",
            highest_sequence=5,
            failed_releases=(),
            now_utc=now,
            clock_synced=True,
        )
        assert r_big.reason == "sequence_out_of_range" and r_big.document_accepted is False

        # Fault 2: high sequence (500) + expired -> refused, document_accepted=False.
        expired_hi = _sign_payload(
            {
                **base_payload,
                "expires_at": (now - dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            }
        )
        r_exp = upd_judge.judge_channel(
            expired_hi,
            keyring_path=pki["keyring"],
            expected_platform="rpi5-arm64",
            expected_channel="stable",
            running_release="0.13.0+11111111",
            station_id="01960000-0000-7000-8000-000000000001",
            station_group="default",
            highest_sequence=5,
            failed_releases=(),
            now_utc=now,
            clock_synced=True,
        )
        assert r_exp.reason == "channel_expired" and r_exp.document_accepted is False

        # Fault 3: high sequence (500) + wrong channel -> refused, document_accepted=False.
        wrong_ch = _sign_payload({**base_payload, "channel": "beta"})
        r_ch = upd_judge.judge_channel(
            wrong_ch,
            keyring_path=pki["keyring"],
            expected_platform="rpi5-arm64",
            expected_channel="stable",
            running_release="0.13.0+11111111",
            station_id="01960000-0000-7000-8000-000000000001",
            station_group="default",
            highest_sequence=5,
            failed_releases=(),
            now_utc=now,
            clock_synced=True,
        )
        assert r_ch.reason == "channel_mismatch" and r_ch.document_accepted is False

        # Verify Apply keeps highest_sequence at 5 when presented with expired_hi in spool!
        st = _setup_station(tmp_path, pki=pki, base_url="http://127.0.0.1:9")
        h = st["harness"]
        sw = h.make_switcher()
        a_env = upd_apply.ApplyEnvironment(
            switcher=sw,
            data_dir=h.data_dir,
            spool_dir=st["spool_dir"],
            run_dir=st["upd_run_dir"],
            update_env_path=st["update_env"],
            station_id_path=st["station_id_path"],
            keyring_path=h.keyring_path,
            now_utc=lambda: now,
            is_clock_synced=lambda: True,
            model_owner_uid=None,
            model_owner_gid=None,
        )
        sk = upd_state.sequence_key("http://127.0.0.1:9", "rpi5-arm64", "stable")
        cs = upd_state.ClientState(sequences={sk: 5})
        upd_state.write_client_state_durable(a_env.client_state_path, cs)
        (st["spool_dir"] / "channel.json").write_bytes(expired_hi)
        doc = upd_apply.run_apply(a_env)
        assert doc["reason"] == "channel_expired"
        assert upd_state.read_client_state(a_env.client_state_path).sequences[sk] == 5


@pytest.mark.unit
class TestEndToEndPullUpdateAndControls:
    """R1, R3, R4, R5, R6, R6a, R6b, R7, R9, R12 end-to-end without a Pi."""

    def test_r12_e2e_happy_path_with_models_window_85pct_disk_and_confirmation(
        self, tmp_path: Path
    ) -> None:
        """R1/R4/R5/R6/R9/R12: real tree + loopback server + model + 85% full disk -> confirmed."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        model_bytes = b"NEW-MODEL-ONNX-BYTES" * 128
        model_sha = hashlib.sha256(model_bytes).hexdigest()
        cache = tmp_path / "model-cache"
        (cache / "birdnet").mkdir(parents=True)
        (cache / "birdnet" / "new_model.onnx").write_bytes(model_bytes)
        (cache / "birdnet" / "MODEL_LICENSE.txt").write_text("Apache-2.0\n", encoding="utf-8")

        rel_models = [
            {
                "id": "birdnet-new",
                "path": "birdnet/new_model.onnx",
                "source_url": "https://example.invalid/new_model.onnx",
                "size_bytes": len(model_bytes),
                "sha256": model_sha,
                "license": "Apache-2.0",
            }
        ]
        b2 = _build_signed_bundle(
            tmp_path / "b2",
            release="0.14.0+22222222",
            key=pki["key"],
            cert=pki["cert"],
            release_models=rel_models,
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            model_cache=cache,
            now_utc=now,
        )

        # Keep an existing model of the running release on data to verify R5 never removes it.
        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            old_model = h.models_dir / "birdnet" / "old_model.onnx"
            old_model.parent.mkdir(parents=True, exist_ok=True)
            old_model.write_bytes(b"OLD-RUNNING-MODEL")

            # R6 test: data is 85 % full (100 GiB total, 15 GiB free -> > 3 GiB and > 5 %).
            data_total = 100 * 1024**3
            data_free = 15 * 1024**3
            h.free_space_bytes = data_free

            clock = {"now": now}
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (data_total, data_free),
                sleep=lambda _s: None,
            )
            sw = h.make_switcher()
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )

            # Fetch outside window (09:00 UTC).
            f_res = upd_fetch.run_fetch(f_env)
            assert f_res.bundle_ready is True and f_res.models_ready is True

            # Verify R1: User-Agent is silvasonic-update/<release> and NO station_id in requests!
            station_id = st["station_id_path"].read_text("utf-8").strip()
            assert srv.requests
            for req in srv.requests:
                assert req["headers"]["user-agent"] == "silvasonic-update/0.13.0+11111111"
                assert station_id not in req["path"]
                assert all(station_id not in v for v in req["headers"].values())

            # Apply outside window (09:00 UTC): installs slot B + model, waits for 11:00 window!
            doc1 = upd_apply.run_apply(a_env)
            assert doc1["phase"] == "installed_waiting_for_window"
            assert doc1["reason"] == "outside_window"
            assert h.boot_backend.tryboot_armed is False
            assert (h.models_dir / "birdnet" / "new_model.onnx").read_bytes() == model_bytes
            assert (
                stat.S_IMODE((h.models_dir / "birdnet" / "new_model.onnx").stat().st_mode) == 0o644
            )
            assert old_model.read_bytes() == b"OLD-RUNNING-MODEL"

            # Check R9 status.json schema, permissions, and absence of credentials / station_id.
            status_file = st["upd_run_dir"] / "status.json"
            assert stat.S_IMODE(status_file.stat().st_mode) == 0o644
            raw_status = status_file.read_text("utf-8")
            assert station_id not in raw_status
            assert json.loads(raw_status)["schema_version"] == 1

            # Advance clock into update window (11:30 UTC): Apply arms trial!
            clock["now"] = now.replace(hour=11, minute=30)
            doc2 = upd_apply.run_apply(a_env)
            assert doc2["phase"] == "trial"
            assert doc2["reason"] == "activated"
            assert h.boot_backend.tryboot_armed is True

            # Simulate trial boot into slot B and confirm!
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
            assert sw.confirm()["result"] == "confirmed"
            assert h.boot_backend.default_slot() == "b"

    def test_r4_resumable_range_download_rate_limit_metered_and_space(self, tmp_path: Path) -> None:
        """R4: Range resume across restarts, rate-limit pacing, metered refusal, 3 GiB / 5 %."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2",
            release="0.14.0+22222222",
            key=pki["key"],
            cert=pki["cert"],
            root_bytes=b"R" * (160 * 1024),
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        ch, _ = update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(tmp_path, pki=pki, base_url=srv.base_url, rate_limit_kib=64)
            h = st["harness"]
            sleeps: list[float] = []
            metered = {"val": True}
            disk = {"total": 20 * 1024**3, "free": 2 * 1024**3}

            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                monotonic=lambda: 0.0,
                sleep=lambda s: sleeps.append(s),
                is_clock_synced=lambda: True,
                is_metered=lambda: metered["val"],
                disk_usage=lambda _p: (disk["total"], disk["free"]),
            )

            # 1. Metered connection refuses download.
            r_met = upd_fetch.run_fetch(f_env)
            assert r_met.reason == "metered_connection" and r_met.bundle_ready is False

            # 2. Unmetered, but only 2 GiB free (< 3 GiB) -> insufficient_space.
            metered["val"] = False
            r_sp = upd_fetch.run_fetch(f_env)
            assert r_sp.reason == "insufficient_space" and r_sp.bundle_ready is False

            # 3. 100 GiB total, 4 GiB free (> 3 GiB, but < 5 % = 5 GiB) -> insufficient_space.
            disk["total"] = 100 * 1024**3
            disk["free"] = 4 * 1024**3
            r_pct = upd_fetch.run_fetch(f_env)
            assert r_pct.reason == "insufficient_space"

            # 4. Enough space, first transfer truncated halfway -> resumable .part kept!
            disk["free"] = 10 * 1024**3
            half = ch.bundle.size_bytes // 2
            srv.truncate_bundle_at = half
            r_part = upd_fetch.run_fetch(f_env)
            assert r_part.reason == "download_incomplete" and r_part.phase == "downloading"
            part_file = st["spool_dir"] / "bundles" / f"{ch.bundle.sha256}.slot.tar.part"
            assert part_file.is_file() and part_file.stat().st_size == half

            # 5. Next run resumes via Range: bytes=<half>- and completes with pacing sleeps!
            srv.truncate_bundle_at = None
            srv.requests.clear()
            r_done = upd_fetch.run_fetch(f_env)
            assert r_done.bundle_ready is True and r_done.percent == 100
            assert any(req["headers"].get("range") == f"bytes={half}-" for req in srv.requests), (
                srv.requests
            )
            assert sleeps, "expected rate-limit pacing sleeps"

    def test_r12_all_security_controls_refused_with_unchanged_slot(self, tmp_path: Path) -> None:
        """R12: refuse every forged/tampered/spool-attack control with slot untouched."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        pki_foreign = _make_pki(tmp_path / "pki-foreign")
        b_old = _build_signed_bundle(
            tmp_path / "b-old", release="0.12.0+00000001", key=pki["key"], cert=pki["cert"]
        )
        b_new = _build_signed_bundle(
            tmp_path / "b-new", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        b_foreign = _build_signed_bundle(
            tmp_path / "b-for",
            release="0.14.0+33333333",
            key=pki_foreign["key"],
            cert=pki_foreign["cert"],
        )
        b_amd64 = _build_signed_bundle(
            tmp_path / "b-x86",
            release="0.14.0+44444444",
            platform="vm-amd64",
            key=pki["key"],
            cert=pki["cert"],
        )

        tree = tmp_path / "tree"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        _ch1, _ = update_channel.publish_bundle(
            tree=tree,
            bundle_path=b_new,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )
        stable_path = tree / "v1" / "rpi5-arm64" / "stable.json"
        ch1_bytes = stable_path.read_bytes()

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()
            clock = {"now": now}

            def _run_pair() -> tuple[upd_fetch.FetchResult, dict[str, Any]]:
                f_env = upd_fetch.FetchEnvironment(
                    spool_dir=st["spool_dir"],
                    models_dir=h.models_dir,
                    keyring_path=h.keyring_path,
                    update_env_path=st["update_env"],
                    station_id_path=st["station_id_path"],
                    running_release=lambda: "0.13.0+11111111",
                    now_utc=lambda: clock["now"],
                    is_clock_synced=lambda: True,
                    is_metered=lambda: False,
                    disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                    sleep=lambda _s: None,
                )
                a_env = upd_apply.ApplyEnvironment(
                    switcher=sw,
                    data_dir=h.data_dir,
                    spool_dir=st["spool_dir"],
                    run_dir=st["upd_run_dir"],
                    update_env_path=st["update_env"],
                    station_id_path=st["station_id_path"],
                    keyring_path=h.keyring_path,
                    now_utc=lambda: clock["now"],
                    is_clock_synced=lambda: True,
                    model_owner_uid=None,
                    model_owner_gid=None,
                )
                return upd_fetch.run_fetch(f_env, bypass_backoff=True), upd_apply.run_apply(a_env)

            def _assert_slot_b_untouched() -> None:
                cur = slot_state.read_state(h.state_path)
                assert cur is not None and cur.slots["b"].status == "empty"
                assert h.boot_backend.tryboot_armed is False

            # 1. Server sends more bytes than signed.
            srv.extra_bundle_bytes = b"EXTRA"
            f1, a1 = _run_pair()
            assert f1.reason == "download_size_exceeded"
            assert a1["reason"] == "download_size_exceeded"
            _assert_slot_b_untouched()
            srv.extra_bundle_bytes = b""

            # 2. Paused channel (seq 2).
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                paused=True,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            _, a_paused = _run_pair()
            assert a_paused["reason"] == "channel_paused"
            _assert_slot_b_untouched()

            # 3. Replayed older channel file (seq 1 < persisted seq 2).
            stable_path.write_bytes(ch1_bytes)
            _, a_rep = _run_pair()
            assert a_rep["reason"] == "sequence_replay"
            _assert_slot_b_untouched()

            # 4. Expired channel file (seq 3, expires_at < clock["now"]).
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                paused=False,
                days=1,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            clock["now"] = now + dt.timedelta(days=2)
            _, a_exp = _run_pair()
            assert a_exp["reason"] == "channel_expired"
            _assert_slot_b_untouched()
            clock["now"] = now

            # 5. Foreign CA channel file.
            foreign_tree = tmp_path / "foreign-tree"
            foreign_tree.mkdir()
            update_channel.publish_bundle(
                tree=foreign_tree,
                bundle_path=b_foreign,
                channel="stable",
                percent=100,
                min_sequence=10,
                key_path=pki_foreign["key"],
                cert_path=pki_foreign["cert"],
                keyring_path=pki_foreign["keyring"],
                now_utc=now,
            )
            stable_path.write_bytes(
                (foreign_tree / "v1" / "rpi5-arm64" / "stable.json").read_bytes()
            )
            _, a_for = _run_pair()
            assert a_for["reason"] == "certificate_untrusted"
            _assert_slot_b_untouched()

            # 6. Channel file for another channel (beta served at stable.json).
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b_new,
                channel="beta",
                percent=100,
                min_sequence=10,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            stable_path.write_bytes((tree / "v1" / "rpi5-arm64" / "beta.json").read_bytes())
            _, a_ch = _run_pair()
            assert a_ch["reason"] == "channel_mismatch"
            _assert_slot_b_untouched()

            # 7. Channel file for another platform (vm-amd64 served at rpi5-arm64/stable.json).
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b_amd64,
                channel="stable",
                percent=100,
                min_sequence=10,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            stable_path.write_bytes((tree / "v1" / "vm-amd64" / "stable.json").read_bytes())
            _, a_plat = _run_pair()
            assert a_plat["reason"] == "platform_mismatch"
            _assert_slot_b_untouched()

            # 8. Release below running release (0.12.0 < 0.13.0).
            stable_path.unlink()
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b_old,
                channel="stable",
                percent=100,
                min_sequence=11,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            _, a_old = _run_pair()
            assert a_old["reason"] == "up_to_date"
            _assert_slot_b_untouched()

            # 9. Altered bundle on server (same length, flipped byte) -> refused by Fetch!
            ch_live, _ = update_channel.publish_bundle(
                tree=tree,
                bundle_path=b_new,
                channel="stable",
                percent=100,
                min_sequence=12,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=now,
            )
            srv_bundle = tree / "v1" / "rpi5-arm64" / ch_live.bundle.path
            orig_bundle_bytes = srv_bundle.read_bytes()
            altered = bytearray(orig_bundle_bytes)
            altered[-1] ^= 0xFF
            srv_bundle.write_bytes(bytes(altered))
            f_alt, a_alt = _run_pair()
            assert f_alt.reason == "bundle_hash_mismatch"
            assert a_alt["reason"] == "bundle_hash_mismatch"
            _assert_slot_b_untouched()
            srv_bundle.write_bytes(orig_bundle_bytes)

            # 10. Truncated bundle on server -> download_incomplete, slot untouched.
            srv.truncate_bundle_at = len(orig_bundle_bytes) // 2
            f_tr, a_tr = _run_pair()
            assert f_tr.reason == "download_incomplete"
            assert a_tr["reason"] == "download_incomplete"
            _assert_slot_b_untouched()
            srv.truncate_bundle_at = None

            # 11. Spool swapped between Fetch and Apply (content swap, symlink, hard link)!
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            assert upd_fetch.run_fetch(f_env, bypass_backoff=True).bundle_ready is True
            spooled = st["spool_dir"] / "bundles" / f"{ch_live.bundle.sha256}.slot.tar"

            # 11a: swapped content in spool -> Apply refuses bundle_hash_mismatch.
            spooled.write_bytes(bytes(altered))
            assert upd_apply.run_apply(a_env)["reason"] == "bundle_hash_mismatch"
            _assert_slot_b_untouched()

            # 11b: symlink in spool -> Apply refuses spool_invalid.
            decoy = tmp_path / "decoy.tar"
            decoy.write_bytes(orig_bundle_bytes)
            spooled.unlink()
            spooled.symlink_to(decoy)
            assert upd_apply.run_apply(a_env)["reason"] == "spool_invalid"
            _assert_slot_b_untouched()

            # 11c: hard link in spool (st_nlink == 2) -> Apply refuses spool_invalid.
            spooled.unlink()
            os.link(decoy, spooled)
            assert upd_apply.run_apply(a_env)["reason"] == "spool_invalid"
            _assert_slot_b_untouched()

    def test_r1_redirect_downgrade_and_oversized_channel_refused(self, tmp_path: Path) -> None:
        """R1: redirect to non-loopback HTTP and >64 KiB channel response are refused."""
        pki = _make_pki(tmp_path / "pki")
        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(tmp_path, pki=pki, base_url=srv.base_url)
            h = st["harness"]
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )

            # Oversized channel (> 64 KiB) refused.
            srv.oversize_channel_bytes = 65 * 1024
            r_over = upd_fetch.run_fetch(f_env, bypass_backoff=True)
            assert r_over.reason == "envelope_too_large"
            srv.oversize_channel_bytes = None

            # Redirect to non-loopback plain HTTP refused.
            srv.redirect_to = "http://evil.example.invalid/channel.json"
            r_redir = upd_fetch.run_fetch(f_env, bypass_backoff=True)
            assert r_redir.reason == "network_unreachable"

    def test_r3_unsynced_clock_and_backoff_never_faster_than_timer(self, tmp_path: Path) -> None:
        """R3: unsynced clock -> clock_unsynchronized; repeated failures back off >= 6h."""
        pki = _make_pki(tmp_path / "pki")
        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime(2027, 1, 5, 12, 0, tzinfo=dt.UTC)
        clock: dict[str, Any] = {"now": now, "synced": False}

        with _LoopbackUpdateServer(tree) as srv:
            srv.fail_status = 503
            st = _setup_station(tmp_path, pki=pki, base_url=srv.base_url)
            h = st["harness"]
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: clock["synced"],
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )

            # Unsynchronized clock makes zero HTTP requests.
            r_clk = upd_fetch.run_fetch(f_env)
            assert r_clk.reason == "clock_unsynchronized"
            assert srv.requests == []

            # Synced clock, server returns 503 -> 1st backoff is 6 hours.
            clock["synced"] = True
            r1 = upd_fetch.run_fetch(f_env)
            assert r1.reason == "fetch_failed"
            assert len(srv.requests) == 1

            # 3 hours later: still backing off -> no HTTP request!
            clock["now"] = now + dt.timedelta(hours=3)
            r_wait = upd_fetch.run_fetch(f_env)
            assert r_wait.reason == "backoff_waiting"
            assert len(srv.requests) == 1

            # 6 hours later: retries, fails again -> 2nd backoff is 12 hours!
            clock["now"] = now + dt.timedelta(hours=6)
            r2 = upd_fetch.run_fetch(f_env)
            assert r2.reason == "fetch_failed"
            assert len(srv.requests) == 2

            clock["now"] = now + dt.timedelta(hours=14)
            assert upd_fetch.run_fetch(f_env).reason == "backoff_waiting"
            assert len(srv.requests) == 2

            # Operator bypass_backoff runs immediately.
            assert upd_fetch.run_fetch(f_env, bypass_backoff=True).reason == "fetch_failed"
            assert len(srv.requests) == 3

    def test_r5_apply_refuses_to_overwrite_existing_model_with_different_hash(
        self, tmp_path: Path
    ) -> None:
        """R5: Apply never overwrites an existing model file with another SHA-256."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        model_bytes = b"NEW-MODEL-WEIGHTS"
        model_sha = hashlib.sha256(model_bytes).hexdigest()
        cache = tmp_path / "model-cache"
        (cache / "birdnet").mkdir(parents=True)
        (cache / "birdnet" / "shared.onnx").write_bytes(model_bytes)
        (cache / "birdnet" / "MODEL_LICENSE.txt").write_text("MIT\n", encoding="utf-8")

        b2 = _build_signed_bundle(
            tmp_path / "b2",
            release="0.14.0+22222222",
            key=pki["key"],
            cert=pki["cert"],
            release_models=[
                {
                    "id": "m-shared",
                    "path": "birdnet/shared.onnx",
                    "source_url": "https://example.invalid/shared.onnx",
                    "size_bytes": len(model_bytes),
                    "sha256": model_sha,
                    "license": "MIT",
                }
            ],
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            model_cache=cache,
            now_utc=now,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(tmp_path, pki=pki, base_url=srv.base_url)
            h = st["harness"]
            existing = h.models_dir / "birdnet" / "shared.onnx"
            existing.parent.mkdir(parents=True, exist_ok=True)
            existing.write_bytes(b"DIFFERENT-EXISTING-WEIGHTS")

            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            sw = h.make_switcher()
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            assert upd_fetch.run_fetch(f_env).models_ready is True
            res = upd_apply.run_apply(a_env)
            assert res["reason"] == "model_path_conflict"
            assert existing.read_bytes() == b"DIFFERENT-EXISTING-WEIGHTS"

    def test_r6a_r6b_24h_repair_gate_only_one_attempt_and_replaced_mic_clearing(
        self, tmp_path: Path
    ) -> None:
        """R6a/R6b/R7: 24h repair gate, single attempt, and replaced-mic failure clearing."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            # Only microphone is dead (silent).
            h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)
            sw = h.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.05)

            clock: dict[str, Any] = {"now": t0, "synced": False}
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: clock["synced"],
                model_owner_uid=None,
                model_owner_gid=None,
            )
            assert upd_fetch.run_fetch(f_env).bundle_ready is True

            # Unsynchronized clock does NOT start or count towards 24 h!
            upd_apply.run_apply(a_env)
            assert (
                upd_state.read_client_state(a_env.client_state_path).recording_unmet_since is None
            )

            # Synced at t0 -> starts 24 h unmet timer; regular 6 h ticks before 24 h wait.
            clock["synced"] = True
            d_start = upd_apply.run_apply(a_env)
            assert d_start["reason"] == "recording_unmet_waiting"
            assert h.boot_backend.tryboot_armed is False

            for hrs in (6, 12, 18):
                clock["now"] = t0 + dt.timedelta(hours=hrs)
                assert upd_apply.run_apply(a_env)["reason"] == "recording_unmet_waiting"
                assert h.boot_backend.tryboot_armed is False

            clock["now"] = t0 + dt.timedelta(hours=23, minutes=59)
            assert upd_apply.run_apply(a_env)["reason"] == "recording_unmet_waiting"
            assert h.boot_backend.tryboot_armed is False

            # At t0 + 24 h (12:00 next day, inside window): --repair runs and arms trial!
            clock["now"] = t0 + dt.timedelta(hours=24)
            d_rep = upd_apply.run_apply(a_env)
            assert d_rep["phase"] == "trial"
            assert d_rep["reason"] == "repair_armed"
            assert d_rep["repair"] is True
            assert h.boot_backend.tryboot_armed is True

            # Trial boots with the only mic STILL dead -> confirm fails & falls back to slot A!
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222", state="error", active=True)
            assert sw.confirm()["result"] == "failed"
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)

            # Next day (and even after sequence rises!): NOT tried again (1 trial per release!).
            clock["now"] = t0 + dt.timedelta(hours=48)
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=clock["now"],
            )
            upd_fetch.run_fetch(f_env, bypass_backoff=True)
            d_fail = upd_apply.run_apply(a_env)
            assert d_fail["phase"] == "failed"
            assert d_fail["reason"] == "release_failed_previously"
            assert h.boot_backend.tryboot_armed is False

            # M4/R6b: Also produce a genuine non-recorder failure through a real failed trial
            # (Check 2 release_units failure on 0.13.9+other) so R6b proves it stays!
            b_other = _build_signed_bundle(
                tmp_path / "b-other",
                release="0.13.9+other",
                key=pki["key"],
                cert=pki["cert"],
            )
            sw.install(b_other, repair=True)
            sw.activate(repair=True)
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.13.9+other", state="recording", active=True)
            h.failed_units.append("silvasonic-api.service")
            res_other = sw.confirm()
            assert res_other["result"] == "failed" and res_other["failed_check"] == "release_units"
            h.failed_units.clear()
            h.boot_backend.simulate_boot()
            sw.guard()

            # R6b: Operator replaces microphone -> station records on old release!
            h.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
            clock["now"] = t0 + dt.timedelta(hours=72)
            # First run ingests 0.13.9+other failure and starts 24 h healthy streak.
            assert upd_apply.run_apply(a_env)["reason"] == "release_failed_previously"
            for hrs in (78, 84, 90, 95):
                clock["now"] = t0 + dt.timedelta(hours=hrs)
                assert upd_apply.run_apply(a_env)["reason"] == "release_failed_previously"

            # After 24 h uninterrupted healthy recording (t0 + 96 h):
            # 0.14.0+22222222 is cleared and takes the normal way WITHOUT --repair;
            # 0.13.9+other STAYS on failed_releases!
            clock["now"] = t0 + dt.timedelta(hours=96)
            d_norm = upd_apply.run_apply(a_env)
            assert d_norm["phase"] == "trial"
            assert d_norm["reason"] == "activated"
            assert d_norm["repair"] is False
            cs_after = upd_state.read_client_state(a_env.client_state_path)
            assert "0.14.0+22222222" not in cs_after.failed_releases
            assert "0.13.9+other" in cs_after.failed_releases

    def test_r7_power_cut_trial_tried_once_and_operator_retry_and_apply_now(
        self, tmp_path: Path
    ) -> None:
        """R7/R9: power-cut trial fails once; retry clears; apply --now skips window."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=3, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            assert upd_fetch.run_fetch(f_env).bundle_ready is True

            # Outside window (03:00 UTC), operator `apply --now` ignores window and arms trial!
            d_now = upd_apply.run_apply(a_env, now_override=True)
            assert d_now["phase"] == "trial" and d_now["reason"] == "activated"

            # Simulate power cut during trial: slot B boots, guard marks started, power dies
            # before confirm -> firmware boots slot A plainly -> guard logs trial_fallback!
            h.boot_backend.simulate_boot()
            sw.guard()
            h.boot_backend.reboot_plain(force=True)
            h.boot_backend.simulate_boot()
            sw.guard()

            # Next apply records the power-cut failure and refuses to re-arm.
            d_after = upd_apply.run_apply(a_env, now_override=True)
            assert d_after["phase"] == "failed" and d_after["reason"] == "release_failed_previously"
            assert h.boot_backend.tryboot_armed is False

            # Operator runs `silvasonic-update retry`: clears failure, does not re-ingest old log!
            retry_out = upd_apply.run_retry(a_env)
            assert retry_out["cleared"] == ["0.14.0+22222222"]
            d_rearmed = upd_apply.run_apply(a_env, now_override=True)
            assert d_rearmed["phase"] == "trial" and d_rearmed["reason"] == "activated"
            assert h.boot_backend.tryboot_armed is True

    def test_r9_r10_cli_and_systemd_units_compliance(self, tmp_path: Path) -> None:
        """R9/R10: CLI parses all subcommands; units obey ADR-0020, ADR-0056 rule 3, and D1."""
        parser = upd_cli._build_parser()
        for argv in (
            ["status"],
            ["--json", "status"],
            ["check"],
            ["retry"],
            ["retry", "--release", "0.14.0+12345678"],
            ["apply"],
            ["apply", "--now"],
            ["fetch"],
        ):
            ns = parser.parse_args(argv)
            assert ns.command in ("status", "check", "retry", "apply", "fetch")

        # Validate shipped systemd unit files statically.
        unit_dir = ROOT / "deploy" / "slot" / "etc" / "systemd" / "system"
        timer_txt = (unit_dir / "silvasonic-update.timer").read_text("utf-8")
        fetch_txt = (unit_dir / "silvasonic-update-fetch.service").read_text("utf-8")
        apply_txt = (unit_dir / "silvasonic-update-apply.service").read_text("utf-8")

        assert "OnBootSec=15min" in timer_txt
        assert "OnUnitActiveSec=6h" in timer_txt
        assert "RandomizedDelaySec=1h" in timer_txt
        assert "Persistent=true" in timer_txt

        assert "User=silvasonic-update-fetch" in fetch_txt
        assert "ReadWritePaths=/data/update-spool" in fetch_txt
        assert "ProtectSystem=strict" in fetch_txt
        assert "OOMScoreAdjust=500" in fetch_txt

        assert "PrivateNetwork=yes" in apply_txt
        assert "OOMScoreAdjust=400" in apply_txt
        assert "Wants=silvasonic-update-fetch.service" in apply_txt

        for text in (timer_txt, fetch_txt, apply_txt):
            active_lines = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("#")
            )
            assert "silvasonic-recorder@" not in active_lines
            assert "silvasonic-capture.slice" not in active_lines
            assert "Requires=" not in active_lines
            assert "FailureAction=" not in active_lines

        # Verify silvasonic_slot.units accepts the shipped deploy/slot tree.
        from silvasonic_slot import units as slot_units

        assert slot_units.validate_slot_root_units(ROOT / "deploy" / "slot") == []

    def test_d5_manual_and_notify_modes_never_touch_slot(self, tmp_path: Path) -> None:
        """D5/R9: manual makes zero requests; notify fetches channel, skips bundle & slot."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )

        with _LoopbackUpdateServer(tree) as srv:
            # 1. manual mode -> zero HTTP requests, disabled status.
            st_m = _setup_station(
                tmp_path / "m", pki=pki, base_url=srv.base_url, mode="manual", timezone="UTC"
            )
            hm = st_m["harness"]
            fm = upd_fetch.run_fetch(
                upd_fetch.FetchEnvironment(
                    spool_dir=st_m["spool_dir"],
                    models_dir=hm.models_dir,
                    keyring_path=hm.keyring_path,
                    update_env_path=st_m["update_env"],
                    station_id_path=st_m["station_id_path"],
                    running_release=lambda: "0.13.0+11111111",
                    now_utc=lambda: now,
                    is_clock_synced=lambda: True,
                    is_metered=lambda: False,
                    disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                    sleep=lambda _s: None,
                )
            )
            assert fm.reason == "mode_manual"
            assert srv.requests == []
            am = upd_apply.run_apply(
                upd_apply.ApplyEnvironment(
                    switcher=hm.make_switcher(),
                    data_dir=hm.data_dir,
                    spool_dir=st_m["spool_dir"],
                    run_dir=st_m["upd_run_dir"],
                    update_env_path=st_m["update_env"],
                    station_id_path=st_m["station_id_path"],
                    keyring_path=hm.keyring_path,
                    now_utc=lambda: now,
                    is_clock_synced=lambda: True,
                    model_owner_uid=None,
                    model_owner_gid=None,
                )
            )
            assert am["phase"] == "disabled" and am["reason"] == "mode_manual"

            # 2. notify mode -> fetches channel only, no bundle download, slot untouched.
            st_n = _setup_station(
                tmp_path / "n", pki=pki, base_url=srv.base_url, mode="notify", timezone="UTC"
            )
            hn = st_n["harness"]
            fn = upd_fetch.run_fetch(
                upd_fetch.FetchEnvironment(
                    spool_dir=st_n["spool_dir"],
                    models_dir=hn.models_dir,
                    keyring_path=hn.keyring_path,
                    update_env_path=st_n["update_env"],
                    station_id_path=st_n["station_id_path"],
                    running_release=lambda: "0.13.0+11111111",
                    now_utc=lambda: now,
                    is_clock_synced=lambda: True,
                    is_metered=lambda: False,
                    disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                    sleep=lambda _s: None,
                )
            )
            assert fn.reason == "notify_only" and fn.bundle_ready is False
            assert len(srv.requests) == 1 and srv.requests[0]["path"].endswith("/stable.json")
            an = upd_apply.run_apply(
                upd_apply.ApplyEnvironment(
                    switcher=hn.make_switcher(),
                    data_dir=hn.data_dir,
                    spool_dir=st_n["spool_dir"],
                    run_dir=st_n["upd_run_dir"],
                    update_env_path=st_n["update_env"],
                    station_id_path=st_n["station_id_path"],
                    keyring_path=hn.keyring_path,
                    now_utc=lambda: now,
                    is_clock_synced=lambda: True,
                    model_owner_uid=None,
                    model_owner_gid=None,
                )
            )
            assert an["phase"] == "idle" and an["reason"] == "notify_only"
            assert an["offered_release"] == "0.14.0+22222222"
            assert hn.boot_backend.tryboot_armed is False

    def test_r6_apply_guards_first_boot_trial_unconfirmed_and_stale_spool(
        self, tmp_path: Path
    ) -> None:
        """R6/R4: refuse while provisioned.json, pending_trial, or unconfirmed slot; prune spool."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()

            # Place a stale bundle in spool before fetching -> R4 cleanup removes it.
            stale_file = st["spool_dir"] / "bundles" / ("0" * 64 + ".slot.tar")
            stale_file.parent.mkdir(parents=True, exist_ok=True)
            stale_file.write_bytes(b"STALE")

            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            assert upd_fetch.run_fetch(f_env).bundle_ready is True
            assert not stale_file.exists()

            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )

            # Guard 1: provisioned.json present -> first_boot_pending.
            mark = h.data_dir / "update" / "provisioned.json"
            mark.write_text('{"schema_version":1,"state":"pending"}\n', encoding="utf-8")
            d1 = upd_apply.run_apply(a_env)
            assert d1["phase"] == "idle" and d1["reason"] == "first_boot_pending"
            assert h.boot_backend.tryboot_armed is False
            mark.unlink()

            # Guard 2: running slot not confirmed -> slot_unconfirmed.
            s_doc = slot_state.read_state(h.state_path)
            assert s_doc is not None
            s_doc.slots["a"].status = "written"
            slot_state.write_state_durable(h.state_path, s_doc)
            d2 = upd_apply.run_apply(a_env)
            assert d2["phase"] == "idle" and d2["reason"] == "slot_unconfirmed"
            s_doc.slots["a"].status = "confirmed"
            slot_state.write_state_durable(h.state_path, s_doc)

            # Guard 3: pending_trial present -> phase == "trial", reason == "trial_pending".
            s_doc.pending_trial = slot_state.PendingTrial(
                kind="update",
                from_slot="a",
                to_slot="b",
                from_release="0.13.0+11111111",
                to_release="0.14.0+22222222",
                bundle_name="silvasonic-0.14.0+22222222.slot.tar",
                bundle_sha256="a" * 64,
                status="armed",
                armed_at="2026-12-30T12:00:00Z",
                trial_id="t-1",
            )
            slot_state.write_state_durable(h.state_path, s_doc)
            d3 = upd_apply.run_apply(a_env)
            assert d3["phase"] == "trial" and d3["reason"] == "trial_pending"

    def test_r10_build_image_static_check_catches_bad_update_units(self, tmp_path: Path) -> None:
        """R10: build_image.check_root_static rejects missing CLI or bad update unit rules."""
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image

        root = tmp_path / "root"
        shutil.copytree(ROOT / "deploy" / "slot", root, symlinks=True)
        (root / "etc" / "passwd").write_text(
            "silvasonic-update-fetch:x:454:454::/nonexistent:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        (root / "etc" / "group").write_text(
            "silvasonic-update-fetch:x:454:\n",
            encoding="utf-8",
        )
        # Valid copy has zero update-related findings.
        base_findings = build_image.check_root_static(
            root, arch="arm64", check_fstab_generator=False
        )
        assert not [f for f in base_findings if "silvasonic-update" in f or "update unit" in f], (
            base_findings
        )

        # Removing PrivateNetwork=yes from apply service is caught.
        apply_unit = root / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        orig = apply_unit.read_text("utf-8")
        apply_unit.write_text(orig.replace("PrivateNetwork=yes", "PrivateNetwork=no"), "utf-8")
        errs = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("PrivateNetwork=yes" in e for e in errs), errs
        apply_unit.write_text(orig, "utf-8")

        # Adding Before=silvasonic-recorder@.service is caught.
        fetch_unit = root / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service"
        orig_f = fetch_unit.read_text("utf-8")
        fetch_unit.write_text(
            orig_f.replace("[Unit]\n", "[Unit]\nBefore=silvasonic-recorder@mic0.service\n"),
            "utf-8",
        )
        errs_b = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("Before=" in e for e in errs_b), errs_b
        fetch_unit.write_text(orig_f, "utf-8")

        # Removing CLI entrypoint is caught.
        (root / "usr" / "local" / "sbin" / "silvasonic-update").unlink()
        errs2 = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("silvasonic-update" in e for e in errs2), errs2

    def test_h1_apply_never_creates_missing_spool_directory(self, tmp_path: Path) -> None:
        """H1: Apply must never create /data/update-spool as root when absent on an upgrade."""
        pki = _make_pki(tmp_path / "pki")
        st = _setup_station(
            tmp_path, pki=pki, base_url="http://127.0.0.1:9", mode="manual", timezone="UTC"
        )
        h = st["harness"]
        spool_dir = st["spool_dir"]
        shutil.rmtree(spool_dir)
        assert not spool_dir.exists()

        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        a_env = upd_apply.ApplyEnvironment(
            switcher=h.make_switcher(),
            data_dir=h.data_dir,
            spool_dir=spool_dir,
            run_dir=st["upd_run_dir"],
            update_env_path=st["update_env"],
            station_id_path=st["station_id_path"],
            keyring_path=h.keyring_path,
            now_utc=lambda: now,
            is_clock_synced=lambda: True,
            model_owner_uid=None,
            model_owner_gid=None,
        )
        doc = upd_apply.run_apply(a_env)
        assert doc["reason"] == "mode_manual"
        assert not spool_dir.exists(), "Apply created missing spool_dir as root (H1)"

    def test_h1_l12_tmpfiles_creates_spool_and_inaccessible_paths_safe(
        self, tmp_path: Path
    ) -> None:
        """H1/L12: tmpfiles.d creates /data/update-spool as 454; InaccessiblePaths use '-'."""
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image

        tmpfiles_conf = ROOT / "deploy" / "slot" / "etc" / "tmpfiles.d" / "silvasonic-update.conf"
        assert tmpfiles_conf.is_file(), "missing deploy/slot/etc/tmpfiles.d/silvasonic-update.conf"
        conf_lines = [
            ln.strip()
            for ln in tmpfiles_conf.read_text("utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        assert any(
            ln.split()[:5]
            == [
                "d",
                "/data/update-spool",
                "0750",
                "silvasonic-update-fetch",
                "silvasonic-update-fetch",
            ]
            for ln in conf_lines
        ), conf_lines

        fetch_unit = (
            ROOT
            / "deploy"
            / "slot"
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-update-fetch.service"
        ).read_text("utf-8")
        assert "systemd-tmpfiles-setup.service" in fetch_unit

        inacc_tokens: list[str] = []
        for raw in fetch_unit.splitlines():
            ln = raw.strip()
            if ln.startswith("InaccessiblePaths="):
                inacc_tokens.extend(ln.split("=", 1)[1].split())
        assert inacc_tokens, "Fetch unit missing InaccessiblePaths="
        assert all(tok.startswith("-") for tok in inacc_tokens), inacc_tokens
        for required_hidden in (
            "-/data/update",
            "-/data/silvasonic/database",
            "-/var/lib/silvasonic/database",
            "-/etc/silvasonic/credentials",
            "-/data/identity/credentials",
        ):
            assert required_hidden in inacc_tokens, f"missing {required_hidden} in {inacc_tokens}"

        # Static check must fail if tmpfiles.d creator is missing for /data/update-spool.
        root = tmp_path / "root"
        shutil.copytree(ROOT / "deploy" / "slot", root, symlinks=True)
        (root / "etc" / "passwd").write_text(
            "silvasonic-update-fetch:x:454:454::/nonexistent:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        (root / "etc" / "group").write_text(
            "silvasonic-update-fetch:x:454:\n",
            encoding="utf-8",
        )
        (root / "etc" / "tmpfiles.d" / "silvasonic-update.conf").unlink()
        errs = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("tmpfiles" in e.lower() or "update-spool" in e for e in errs), errs

    def test_h2_check_starts_systemd_units_never_calls_run_fetch_in_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """H2: `silvasonic-update check` starts the two systemd units and never calls run_fetch."""
        run_dir = tmp_path / "run-update"
        run_dir.mkdir()
        spool_dir = tmp_path / "spool"
        spool_dir.mkdir()
        status_doc = upd_state.build_status_document(
            mode="auto",
            channel="stable",
            group="default",
            running_release="0.13.0+11111111",
            offered_release=None,
            phase="idle",
            reason="up_to_date",
            percent=None,
            last_check="2027-01-01T12:00:00Z",
            last_success="2027-01-01T12:00:00Z",
            next_window="2027-01-02T11:00:00Z",
        )
        upd_state.write_status_file(run_dir / "status.json", status_doc)

        def _forbid_in_process(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("check must run through systemd units, never in-process (H2)")

        monkeypatch.setattr(upd_cli, "run_fetch", _forbid_in_process)
        monkeypatch.setattr(upd_cli, "run_apply", _forbid_in_process)

        started: list[str] = []
        force_seen_during_apply = False

        def _fake_unit_runner(unit: str) -> int:
            nonlocal force_seen_during_apply
            started.append(unit)
            if unit == "silvasonic-update-apply.service":
                force_seen_during_apply = (run_dir / "force-check").is_file()
            return 0

        rc = upd_cli.main(
            ["--json", "--run-dir", str(run_dir), "--spool-dir", str(spool_dir), "check"],
            euid=0,
            unit_runner=_fake_unit_runner,
        )
        assert rc == 0
        assert started == ["silvasonic-update-apply.service"]
        assert force_seen_during_apply is True
        assert not (run_dir / "force-check").exists()
        assert json.loads(capsys.readouterr().out)["reason"] == "up_to_date"

        # Non-root caller fails cleanly without traceback and touches nothing in spool.
        rc_nonroot = upd_cli.main(
            ["--run-dir", str(run_dir), "--spool-dir", str(spool_dir), "check"],
            euid=1000,
            unit_runner=_fake_unit_runner,
        )
        assert rc_nonroot != 0
        assert "root" in capsys.readouterr().err.lower()
        assert list(spool_dir.iterdir()) == []

    def test_r3_r9_cli_main_executes_status_retry_apply_now_and_fetch_exit_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """R3/R9/M4: exercise status, fetch (R3 exit 0 + force-check), retry, and apply --now."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=3, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            days=1,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()
            clock: dict[str, Any] = {"now": t0, "synced": False}

            def _make_f_env(_args: Any) -> upd_fetch.FetchEnvironment:
                return upd_fetch.FetchEnvironment(
                    spool_dir=st["spool_dir"],
                    models_dir=h.models_dir,
                    keyring_path=h.keyring_path,
                    update_env_path=st["update_env"],
                    station_id_path=st["station_id_path"],
                    running_release=lambda: "0.13.0+11111111",
                    now_utc=lambda: clock["now"],
                    is_clock_synced=lambda: clock["synced"],
                    is_metered=lambda: False,
                    disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                    sleep=lambda _s: None,
                )

            def _make_a_env(_args: Any) -> upd_apply.ApplyEnvironment:
                return upd_apply.ApplyEnvironment(
                    switcher=sw,
                    data_dir=h.data_dir,
                    spool_dir=st["spool_dir"],
                    run_dir=st["upd_run_dir"],
                    update_env_path=st["update_env"],
                    station_id_path=st["station_id_path"],
                    keyring_path=h.keyring_path,
                    now_utc=lambda: clock["now"],
                    is_clock_synced=lambda: clock["synced"],
                    model_owner_uid=None,
                    model_owner_gid=None,
                )

            common = [
                "--data-dir",
                str(h.data_dir),
                "--spool-dir",
                str(st["spool_dir"]),
                "--run-dir",
                str(st["upd_run_dir"]),
                "--update-env",
                str(st["update_env"]),
                "--station-id-file",
                str(st["station_id_path"]),
                "--keyring",
                str(h.keyring_path),
            ]

            # 1. R3 exit 0 via cli.main for unsynced clock, unreachable server, and expired channel.
            assert upd_cli.main(["--json", *common, "fetch"], fetch_env_factory=_make_f_env) == 0
            assert json.loads(capsys.readouterr().out)["reason"] == "clock_unsynchronized"

            clock["synced"] = True
            srv.fail_status = 503
            assert upd_cli.main(["--json", *common, "fetch"], fetch_env_factory=_make_f_env) == 0
            assert json.loads(capsys.readouterr().out)["reason"] == "fetch_failed"

            # force-check marker bypasses backoff so next fetch immediately hits server again.
            srv.fail_status = None
            clock["now"] = t0 + dt.timedelta(days=2)
            (st["upd_run_dir"] / "force-check").write_text("1\n", encoding="utf-8")
            assert upd_cli.main(["--json", *common, "fetch"], fetch_env_factory=_make_f_env) == 0
            assert json.loads(capsys.readouterr().out)["reason"] == "channel_expired"
            (st["upd_run_dir"] / "force-check").unlink()

            # 2. Fetch valid bundle, run apply --now via cli.main outside window -> unit arms trial!
            clock["now"] = t0
            assert (
                upd_cli.main(
                    ["--json", *common, "fetch", "--bypass-backoff"],
                    fetch_env_factory=_make_f_env,
                )
                == 0
            )
            capsys.readouterr()

            def _sim_apply_unit(unit: str) -> int:
                assert unit == "silvasonic-update-apply.service"
                return upd_cli.main(
                    [*common, "apply"],
                    euid=0,
                    apply_env_factory=_make_a_env,
                )

            assert (
                upd_cli.main(
                    ["--json", *common, "apply", "--now"],
                    euid=0,
                    unit_runner=_sim_apply_unit,
                )
                == 0
            )
            # Strip plain stdout from the simulated unit before JSON output from apply --now.
            raw_out = capsys.readouterr().out
            apply_out = json.loads(raw_out[raw_out.index("{") :])
            assert apply_out["phase"] == "trial" and apply_out["reason"] == "activated"

            # 3. `status` (plain + JSON) reads written status.json and exits 0.
            assert upd_cli.main(["--json", *common, "status"]) == 0
            assert json.loads(capsys.readouterr().out)["phase"] == "trial"
            assert upd_cli.main([*common, "status"]) == 0
            assert "phase: trial" in capsys.readouterr().out

            # 4. `retry` via cli.main executes cleanly and clears failures.
            cs = upd_state.read_client_state(h.data_dir / "update" / "client-state.json")
            cs.failed_releases["0.14.0+22222222"] = upd_state.FailedReleaseRecord(
                release="0.14.0+22222222",
                result="trial_fallback",
                reason="trial_fallback",
                failed_at="2027-01-01T00:00:00Z",
            )
            upd_state.write_client_state_durable(h.data_dir / "update" / "client-state.json", cs)
            assert (
                upd_cli.main(["--json", *common, "retry"], euid=0, apply_env_factory=_make_a_env)
                == 0
            )
            assert json.loads(capsys.readouterr().out)["cleared"] == ["0.14.0+22222222"]

    def test_m2_l2_l3_l10_m4_fetch_throttling_unsized_model_deadline_redirects_rate_and_nm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2/L2/L3/L10/M4: fetch write throttle, unsized cap, 30s deadline, redirects, rate, NM."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")

        # 1. M2 + M4 rate limit: download an incompressible ~3 MiB bundle (~48 chunks of 64 KiB).
        #    Assert fetch-state writes <= 25 (throttled, not 1 per 64 KiB chunk) AND
        #    monotonic simulated elapsed time matches rate_limit_kib within 15%.
        big_root = os.urandom(3 * 1024 * 1024)
        b_big = _build_signed_bundle(
            tmp_path / "b-big",
            release="0.14.0+22222222",
            key=pki["key"],
            cert=pki["cert"],
            root_bytes=big_root,
        )
        tree = tmp_path / "tree-m2"
        tree.mkdir()
        now = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b_big,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )
        bundle_bytes = b_big.stat().st_size

        state_writes = 0
        orig_record = upd_fetch._record_fetch_status

        def _counting_record(*args: Any, **kwargs: Any) -> None:
            nonlocal state_writes
            state_writes += 1
            orig_record(*args, **kwargs)

        monkeypatch.setattr(upd_fetch, "_record_fetch_status", _counting_record)

        mono_now = {"t": 100.0}
        slept: list[float] = []

        def _fake_sleep(sec: float) -> None:
            slept.append(sec)
            mono_now["t"] += sec

        with _LoopbackUpdateServer(tree) as srv:
            rate_kib = 256
            st = _setup_station(
                tmp_path / "m2",
                pki=pki,
                base_url=srv.base_url,
                rate_limit_kib=rate_kib,
            )
            h = st["harness"]
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: now,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                monotonic=lambda: mono_now["t"],
                sleep=_fake_sleep,
            )
            res_big = upd_fetch.run_fetch(f_env)
            assert res_big.bundle_ready is True
            # ~40 chunks of 64 KiB -> throttled progress must write <= 25 times (M2).
            assert state_writes <= 25, f"too many fetch-state writes: {state_writes}"
            # Tight rate-limit check (M4): total simulated sleep matches bundle_bytes / rate.
            expected_s = bundle_bytes / float(rate_kib * 1024)
            total_slept = sum(slept)
            assert 0.85 * expected_s <= total_slept <= 1.15 * expected_s, (
                f"slept {total_slept:.3f}s, expected ~{expected_s:.3f}s"
            )

        monkeypatch.setattr(upd_fetch, "_record_fetch_status", orig_record)

        # 2. L2: unsized model (size_bytes=None) exceeding free-space reserve MUST be refused
        #    with insufficient_space (not downloaded past the 3 GiB / 5% reserve).
        model_bytes = b"M" * (256 * 1024)
        model_sha = hashlib.sha256(model_bytes).hexdigest()
        m_tree = tmp_path / "tree-l2"
        (m_tree / "v1" / "models").mkdir(parents=True)
        (m_tree / "v1" / "models" / model_sha).write_bytes(model_bytes)
        with _LoopbackUpdateServer(m_tree) as srv_m:
            opener_m = upd_fetch.build_http_opener(allow_loopback_http=True)
            # Only 64 KiB of headroom above the reserve -> 256 KiB unsized model must fail!
            ok_m, reason_m, _detail_m, _pct_m = upd_fetch._download_resumable_file(
                url=f"{srv_m.base_url}/v1/models/{model_sha}",
                final_path=tmp_path / "l2-spool" / model_sha,
                expected_sha256=model_sha,
                expected_size=None,
                max_size_bytes=64 * 1024,
                space_limit_bytes=64 * 1024,
                rate_limit_kib=4096,
                user_agent="silvasonic-update/0.13.0",
                opener=opener_m,
                timeout_s=5.0,
                monotonic=lambda: 0.0,
                sleep=lambda _s: None,
            )
            assert ok_m is False and reason_m == "insufficient_space", (ok_m, reason_m)

        # 3. L3: total wall-clock check deadline enforced across chunks + unit TimeoutStartSec.
        fetch_unit = (
            ROOT
            / "deploy"
            / "slot"
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-update-fetch.service"
        ).read_text("utf-8")
        assert "TimeoutStartSec=" in fetch_unit

        class _SlowResp:
            status = 200

            def __init__(self) -> None:
                self._n = 0

            def __enter__(self) -> _SlowResp:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def read(self, _n: int) -> bytes:
                self._n += 1
                return b"x" if self._n <= 5 else b""

        class _SlowOpener(urllib.request.OpenerDirector):
            def open(self, fullurl: Any, data: Any = None, timeout: Any = 30.0) -> Any:
                return _SlowResp()

        tick = {"t": 0.0}

        def _advancing_mono() -> float:
            tick["t"] += 15.0
            return tick["t"]

        body_l3, err_l3, _det_l3 = upd_fetch._fetch_channel_bytes(
            url="https://updates.example.invalid/v1/rpi5-arm64/stable.json",
            user_agent="silvasonic-update/0.13.0",
            opener=_SlowOpener(),
            timeout_s=30.0,
            monotonic=_advancing_mono,
        )
        assert body_l3 is None and err_l3 == "network_unreachable"

        # 4. L10 + M4 redirects:
        #    (a) 6 separate 1-hop redirects on the SAME opener succeed (per-request hop counter).
        #    (b) HTTPS origin redirecting to a REACHABLE loopback HTTP server refuses BEFORE
        #        the target server sees any request!
        redir_tree = tmp_path / "redir-tree"
        redir_tree.mkdir()
        (redir_tree / "ok.txt").write_bytes(b"HELLO")
        with (
            _LoopbackUpdateServer(redir_tree) as srv_target,
            _LoopbackUpdateServer(redir_tree) as srv_redir,
        ):
            srv_redir.redirect_to = f"{srv_target.base_url}/ok.txt"
            opener_loop = upd_fetch.build_http_opener(allow_loopback_http=True)
            for _i in range(6):
                with opener_loop.open(f"{srv_redir.base_url}/go", timeout=5.0) as r:
                    assert r.read() == b"HELLO"

            # M4: HTTPS-only opener redirecting to REACHABLE loopback HTTP target MUST fail
            #     with non-HTTPS error and target sees ZERO requests.
            srv_target.requests.clear()
            handler_https = upd_fetch._SafeRedirectHandler(allow_loopback_http=False)
            https_req = urllib.request.Request("https://updates.example.invalid/stable.json")
            with pytest.raises(urllib.error.URLError, match="non-HTTPS"):
                handler_https.redirect_request(
                    https_req,
                    None,
                    302,
                    "Found",
                    http.client.HTTPMessage(),
                    f"{srv_target.base_url}/ok.txt",
                )
            assert srv_target.requests == []

        # 5. M4 NetworkManager metered parsing (nmcli yes/guess-yes/no + busctl).
        assert upd_fetch._parse_metered_output("yes\n") is True
        assert upd_fetch._parse_metered_output("guess-yes\n") is True
        assert upd_fetch._parse_metered_output("yes (guessed)\n") is True
        assert upd_fetch._parse_metered_output("GENERAL.METERED:yes (guessed)\n") is True
        assert upd_fetch._parse_metered_output("no\n") is False
        assert upd_fetch._parse_metered_output("no (guessed)\n") is False
        assert upd_fetch._parse_metered_output("guess-no\n") is False
        assert upd_fetch._parse_metered_output("unknown\n") is None
        assert upd_fetch._parse_metered_output("u 1\n") is True
        assert upd_fetch._parse_metered_output("u 3\n") is True
        assert upd_fetch._parse_metered_output("u 2\n") is False
        assert upd_fetch._parse_metered_output("u 4\n") is False

    def test_m3_static_unit_checks_catch_all_eight_parsed_and_dropin_mutations(
        self, tmp_path: Path
    ) -> None:
        """M3: both build_image and silvasonic_slot.units catch parsed/drop-in unit mutations."""
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image
        from silvasonic_slot import units as slot_units

        def _make_root(name: str) -> Path:
            r = tmp_path / name
            shutil.copytree(ROOT / "deploy" / "slot", r, symlinks=True)
            (r / "etc" / "passwd").write_text(
                "silvasonic-update-fetch:x:454:454::/nonexistent:/usr/sbin/nologin\n",
                encoding="utf-8",
            )
            (r / "etc" / "group").write_text("silvasonic-update-fetch:x:454:\n", encoding="utf-8")
            return r

        def _both_catch(r: Path, keyword: str) -> None:
            bi_errs = [
                f
                for f in build_image.check_root_static(r, arch="arm64", check_fstab_generator=False)
                if "update" in f.lower() or keyword.lower() in f.lower()
            ]
            su_errs = slot_units.validate_slot_root_units(r)
            assert any(keyword.lower() in e.lower() for e in bi_errs), (
                f"build_image missed {keyword}: {bi_errs}"
            )
            assert any(keyword.lower() in e.lower() for e in su_errs), (
                f"units.py missed {keyword}: {su_errs}"
            )

        # 1. Delete PrivateNetwork=yes directive while comment still contains "PrivateNetwork=yes"!
        r1 = _make_root("m3-del-privnet")
        p1 = r1 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p1.write_text(
            "\n".join(
                ln
                for ln in p1.read_text("utf-8").splitlines()
                if ln.strip() != "PrivateNetwork=yes"
            )
            + "\n",
            encoding="utf-8",
        )
        assert "PrivateNetwork=yes" in p1.read_text("utf-8")  # comment still has it!
        _both_catch(r1, "PrivateNetwork")

        # 2. Append later PrivateNetwork=no (last directive wins).
        r2 = _make_root("m3-later-privnet-no")
        p2 = r2 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p2.write_text(p2.read_text("utf-8") + "PrivateNetwork=no\n", encoding="utf-8")
        _both_catch(r2, "PrivateNetwork")

        # 3. Drop-in overriding PrivateNetwork=no and FailureAction=reboot.
        r3 = _make_root("m3-dropin")
        d3 = r3 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service.d"
        d3.mkdir()
        (d3 / "99-bad.conf").write_text(
            "[Unit]\nFailureAction=reboot\n[Service]\nPrivateNetwork=no\n",
            encoding="utf-8",
        )
        _both_catch(r3, "PrivateNetwork")
        _both_catch(r3, "FailureAction")

        # 4. Append later User=root on Fetch (last directive wins).
        r4 = _make_root("m3-user-root")
        p4 = r4 / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service"
        p4.write_text(p4.read_text("utf-8") + "User=root\n", encoding="utf-8")
        _both_catch(r4, "User=")

        # 5. Remove sandbox/limit lines (ProtectSystem, MemoryMax, OOMScoreAdjust).
        r5 = _make_root("m3-no-sandbox")
        p5 = r5 / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service"
        p5.write_text(
            "\n".join(
                ln
                for ln in p5.read_text("utf-8").splitlines()
                if not ln.strip().startswith(("ProtectSystem=", "MemoryMax=", "OOMScoreAdjust="))
            )
            + "\n",
            encoding="utf-8",
        )
        _both_catch(r5, "ProtectSystem")
        _both_catch(r5, "MemoryMax")
        _both_catch(r5, "OOMScoreAdjust")

        # 6. BindsTo= / PartOf= a Recorder unit.
        r6 = _make_root("m3-bindsto")
        p6 = r6 / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service"
        p6.write_text(
            p6.read_text("utf-8").replace(
                "[Unit]\n", "[Unit]\nBindsTo=silvasonic-recorder@mic0.service\n"
            ),
            encoding="utf-8",
        )
        _both_catch(r6, "BindsTo")

        r6b = _make_root("m3-partof")
        p6b = r6b / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p6b.write_text(
            p6b.read_text("utf-8").replace("[Unit]\n", "[Unit]\nPartOf=silvasonic-capture.slice\n"),
            encoding="utf-8",
        )
        _both_catch(r6b, "PartOf")

        # 7. SuccessAction=reboot.
        r7 = _make_root("m3-success-action")
        p7 = r7 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p7.write_text(
            p7.read_text("utf-8").replace("[Unit]\n", "[Unit]\nSuccessAction=reboot\n"),
            encoding="utf-8",
        )
        _both_catch(r7, "SuccessAction")

        # 8. Requires= on an update unit.
        r8 = _make_root("m3-requires")
        p8 = r8 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p8.write_text(
            p8.read_text("utf-8").replace("[Unit]\n", "[Unit]\nRequires=network-online.target\n"),
            encoding="utf-8",
        )
        _both_catch(r8, "Requires")

    def test_l1_l6_l7_l8_l9_apply_staging_gap_log_cursor_backoff_and_fetch_diag_safety(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1/L6/L7/L8/L9: staging cleanup, >8h gap, >500 log cursor, non-loop, fetch-state."""
        import update_channel

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()
            clock: dict[str, Any] = {"now": t0}

            # L1: seed a leftover stale staged bundle + temp file in /data/update/staging.
            staging_dir = h.data_dir / "update" / "staging"
            staging_dir.mkdir(parents=True, exist_ok=True)
            stale_tar = staging_dir / ("a" * 64 + ".slot.tar")
            stale_tmp = staging_dir / ".partial.tmp.999"
            stale_tar.write_bytes(b"LEFTOVER-STAGED")
            stale_tmp.write_bytes(b"LEFTOVER-TMP")

            # L9: symlinked fetch-state.json and bogus non-RFC3339 timestamps MUST be ignored!
            secret_target = tmp_path / "secret.json"
            secret_target.write_text(
                json.dumps({"last_check": "NOT-A-DATE", "last_success": "BOGUS"}),
                encoding="utf-8",
            )
            (st["spool_dir"] / "fetch-state.json").symlink_to(secret_target)

            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            doc_l1_l9 = upd_apply.run_apply(a_env)
            assert not stale_tar.exists(), "stale staged bundle not cleaned (L1)"
            assert not stale_tmp.exists(), "stale staging temp file not cleaned (L1)"
            assert doc_l1_l9["last_check"] != "NOT-A-DATE"
            assert doc_l1_l9["last_success"] is None
            (st["spool_dir"] / "fetch-state.json").unlink()

            # L9: regular fetch-state.json with bogus timestamp also rejected.
            (st["spool_dir"] / "fetch-state.json").write_text(
                json.dumps({"last_check": "not-rfc3339", "last_success": "2027-99-99"}),
                encoding="utf-8",
            )
            doc_bad_ts = upd_apply.run_apply(a_env)
            assert doc_bad_ts["last_check"] != "not-rfc3339"
            assert doc_bad_ts["last_success"] is None
            (st["spool_dir"] / "fetch-state.json").unlink()

            # L6: two non-recording samples 24 h apart with >8 h gap in between MUST NOT
            #     count as "24 h without interruption"!
            h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)
            cs_gap = upd_state.ClientState()
            rec1, _, elig1 = upd_apply.update_recording_timers(
                cs_gap, sw, now_utc=t0, clock_synced=True
            )
            assert rec1 is False and elig1 is False
            rec2, _, elig2 = upd_apply.update_recording_timers(
                cs_gap, sw, now_utc=t0 + dt.timedelta(hours=24), clock_synced=True
            )
            assert rec2 is False and elig2 is False, (
                "24h jump with no intermediate ticks should NOT satisfy uninterrupted 24h (L6)"
            )
            # With regular 6 h ticks across 24 h, repair IS eligible!
            for hrs in (30, 36, 42, 48):
                _r, _, elig_step = upd_apply.update_recording_timers(
                    cs_gap, sw, now_utc=t0 + dt.timedelta(hours=hrs), clock_synced=True
                )
            assert elig_step is True
            h.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)

            # L7: >550 log entries must NEVER re-ingest old cleared failures or reset timers.
            log_path = h.data_dir / "update" / "update-log.jsonl"
            log_lines = [
                json.dumps(
                    {
                        "timestamp": "2027-01-01T00:00:00Z",
                        "result": "trial_fallback",
                        "to_slot": "b",
                        "to_release": "0.13.5+old00001",
                        "trial_id": "t-old-1",
                        "reason": "old_fail",
                    }
                )
            ]
            for idx in range(550):
                log_lines.append(
                    json.dumps(
                        {
                            "timestamp": f"2027-01-02T{idx // 60:02d}:{idx % 60:02d}:00Z",
                            "result": "install_only",
                            "to_slot": "b",
                            "to_release": "0.13.5+noop",
                            "trial_id": f"noop-{idx}",
                        }
                    )
                )
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            cs_l7 = upd_state.ClientState()
            upd_apply.sync_audit_log_failures(cs_l7, sw)
            assert "0.13.5+old00001" in cs_l7.failed_releases
            # Simulate operator `retry` clearing the old failure; next sync MUST NOT re-add it!
            cs_l7.failed_releases.clear()
            upd_apply.sync_audit_log_failures(cs_l7, sw)
            assert "0.13.5+old00001" not in cs_l7.failed_releases, (
                "old failure >500 lines back was re-ingested (L7)"
            )

            # L8: deterministic install failure for (release, sha256) does NOT re-stage every tick.
            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            assert upd_fetch.run_fetch(f_env).bundle_ready is True

            # Force a deterministic install_failed via a tiny root-b partition.
            orig_root_b = h.partitions["root-b"].read_bytes()
            h.partitions["root-b"].write_bytes(b"\x00" * 1024)
            stage_calls = 0
            orig_stage = upd_apply.stage_verified_file_from_spool

            def _count_stage(*a: Any, **kw: Any) -> None:
                nonlocal stage_calls
                stage_calls += 1
                orig_stage(*a, **kw)

            monkeypatch.setattr(upd_apply, "stage_verified_file_from_spool", _count_stage)
            try:
                d_fail1 = upd_apply.run_apply(a_env)
                assert d_fail1["reason"] == "install_failed"
                assert stage_calls == 1
                # Second tick with identical bundle MUST NOT re-stage it!
                d_fail2 = upd_apply.run_apply(a_env)
                assert d_fail2["phase"] == "failed" and d_fail2["reason"] == "install_failed"
                assert stage_calls == 1, "Apply re-staged the same failing bundle on next tick (L8)"
            finally:
                h.partitions["root-b"].write_bytes(orig_root_b)

    def test_c1_install_spooled_models_symlink_and_existing_dir_safety(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C1: refuse symlinked models or intermediate dirs; preserve existing dir owner/mode."""
        from silvasonic_slot.bundle import ModelSpec

        model_bytes = b"VERIFIED-MODEL-BYTES-C1"
        model_sha = hashlib.sha256(model_bytes).hexdigest()
        spool_dir = tmp_path / "spool"
        (spool_dir / "models").mkdir(parents=True)
        (spool_dir / "models" / model_sha).write_bytes(model_bytes)

        chown_calls: list[tuple[str, int, int]] = []
        fchown_calls: list[tuple[int, int, int]] = []

        monkeypatch.setattr(upd_apply.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            upd_apply.os,
            "chown",
            lambda p, u, g: chown_calls.append((os.path.realpath(p), u, g)),
        )
        monkeypatch.setattr(
            upd_apply.os,
            "fchown",
            lambda fd, u, g: fchown_calls.append((os.fstat(fd).st_ino, u, g)),
        )

        # 1. `models` itself is a symlink to a victim directory -> refused, zero chown/chmod!
        base1 = tmp_path / "case1"
        base1.mkdir()
        victim1 = tmp_path / "victim-etc-1"
        victim1.mkdir(mode=0o700)
        os.chmod(victim1, 0o700)
        (base1 / "models").symlink_to(victim1)

        m1 = ModelSpec(
            id="m1", path="birdnet/m1.onnx", sha256=model_sha, size_bytes=len(model_bytes)
        )
        with pytest.raises(upd_apply.ApplySpoolError) as exc1:
            upd_apply.install_spooled_models(
                (m1,),
                spool_dir=spool_dir,
                models_dir=base1 / "models",
                owner_uid=450,
                owner_gid=450,
            )
        assert exc1.value.reason == "model_path_conflict"
        assert chown_calls == []
        assert fchown_calls == []
        assert stat.S_IMODE(victim1.stat().st_mode) == 0o700
        assert list(victim1.iterdir()) == []

        # 2. Intermediate directory (`models/birdnet`) is a symlink to a victim directory.
        base2 = tmp_path / "case2"
        (base2 / "models").mkdir(parents=True)
        victim2 = tmp_path / "victim-etc-2"
        victim2.mkdir(mode=0o700)
        os.chmod(victim2, 0o700)
        (base2 / "models" / "birdnet").symlink_to(victim2)

        with pytest.raises(upd_apply.ApplySpoolError) as exc2:
            upd_apply.install_spooled_models(
                (m1,),
                spool_dir=spool_dir,
                models_dir=base2 / "models",
                owner_uid=450,
                owner_gid=450,
            )
        assert exc2.value.reason == "model_path_conflict"
        assert chown_calls == []
        assert fchown_calls == []
        assert stat.S_IMODE(victim2.stat().st_mode) == 0o700
        assert list(victim2.iterdir()) == []

        # 3. Existing directories keep their owner and mode; newly created subdirs + file get 450.
        base3 = tmp_path / "case3"
        existing_models = base3 / "models"
        existing_parent = existing_models / "birdnet"
        existing_parent.mkdir(parents=True)
        os.chmod(existing_models, 0o750)
        os.chmod(existing_parent, 0o700)
        existing_models_ino = existing_models.stat().st_ino
        existing_parent_ino = existing_parent.stat().st_ino

        m3 = ModelSpec(
            id="m3",
            path="birdnet/nested/m3.onnx",
            sha256=model_sha,
            size_bytes=len(model_bytes),
        )
        installed = upd_apply.install_spooled_models(
            (m3,),
            spool_dir=spool_dir,
            models_dir=existing_models,
            owner_uid=450,
            owner_gid=450,
        )
        assert installed == 1
        assert chown_calls == []
        assert stat.S_IMODE(existing_models.stat().st_mode) == 0o750
        assert stat.S_IMODE(existing_parent.stat().st_mode) == 0o700
        new_sub = existing_parent / "nested"
        new_file = new_sub / "m3.onnx"
        assert new_file.read_bytes() == model_bytes
        assert stat.S_IMODE(new_sub.stat().st_mode) == 0o755
        assert stat.S_IMODE(new_file.stat().st_mode) == 0o644
        chowned_inos = {ino for ino, _u, _g in fchown_calls}
        assert existing_models_ino not in chowned_inos
        assert existing_parent_ino not in chowned_inos
        assert new_sub.stat().st_ino in chowned_inos
        assert new_file.stat().st_ino in chowned_inos

    def test_c2_transient_install_refusals_retry_permanent_stay_and_apply_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """C2 + lock: only permanent refusals stick; busy Apply lock protects staging & state."""
        import update_channel
        from silvasonic_slot.switcher import SlotRefusalError

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        # 0. Named constant lists only bundle/station-inherent permanent refusal codes.
        perm_codes = upd_apply.PERMANENT_INSTALL_REFUSAL_CODES
        for expected_perm in (
            "platform_mismatch",
            "bundle_older_than_running",
            "schema_head_below_db",
            "partition_too_small",
            "image_hash_mismatch",
            "manifest_invalid",
            "signature_invalid",
        ):
            assert expected_perm in perm_codes
        for expected_transient in (
            "slot_lock_busy",
            "slot_mount_failed",
            "other_slot_mounted",
            "database_unreadable",
            "data_not_mounted",
            "topology_conflict",
            "partition_missing",
            "in_unconfirmed_trial",
            "not_confirmed_slot",
            "model_missing",
        ):
            assert expected_transient not in perm_codes

        with _LoopbackUpdateServer(tree) as srv:
            # 1. Busy slot.lock (slot_lock_busy) is transient -> next run succeeds.
            st1 = _setup_station(
                tmp_path / "sub1",
                pki=pki,
                base_url=srv.base_url,
                window="11:00-14:00",
                timezone="UTC",
            )
            h1 = st1["harness"]
            sw1 = h1.make_switcher()
            f_env1 = upd_fetch.FetchEnvironment(
                spool_dir=st1["spool_dir"],
                models_dir=h1.models_dir,
                keyring_path=h1.keyring_path,
                update_env_path=st1["update_env"],
                station_id_path=st1["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            assert upd_fetch.run_fetch(f_env1).bundle_ready is True

            a_env1 = upd_apply.ApplyEnvironment(
                switcher=sw1,
                data_dir=h1.data_dir,
                spool_dir=st1["spool_dir"],
                run_dir=st1["upd_run_dir"],
                update_env_path=st1["update_env"],
                station_id_path=st1["station_id_path"],
                keyring_path=h1.keyring_path,
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            slot_lock_path = h1.run_dir / "slot.lock"
            slot_lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(slot_lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                d_busy = upd_apply.run_apply(a_env1)
                assert d_busy["phase"] == "idle"
                assert d_busy["reason"] == "install_failed"
                assert (
                    upd_state.read_client_state(a_env1.client_state_path).failed_install_bundles
                    == {}
                )
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            d_after_busy = upd_apply.run_apply(a_env1)
            assert d_after_busy["phase"] == "trial"
            assert d_after_busy["reason"] == "activated"
            assert h1.boot_backend.tryboot_armed is True

            # 2. Transient slot_mount_failed -> next run goes through.
            st2 = _setup_station(
                tmp_path / "sub2",
                pki=pki,
                base_url=srv.base_url,
                window="11:00-14:00",
                timezone="UTC",
            )
            h2 = st2["harness"]
            sw2 = h2.make_switcher()
            f_env2 = upd_fetch.FetchEnvironment(
                spool_dir=st2["spool_dir"],
                models_dir=h2.models_dir,
                keyring_path=h2.keyring_path,
                update_env_path=st2["update_env"],
                station_id_path=st2["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            assert upd_fetch.run_fetch(f_env2).bundle_ready is True
            a_env2 = upd_apply.ApplyEnvironment(
                switcher=sw2,
                data_dir=h2.data_dir,
                spool_dir=st2["spool_dir"],
                run_dir=st2["upd_run_dir"],
                update_env_path=st2["update_env"],
                station_id_path=st2["station_id_path"],
                keyring_path=h2.keyring_path,
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            orig_install2 = sw2.install
            mount_fail_once = {"done": False}

            def _fail_mount_once(bundle_path: Path, **kw: Any) -> dict[str, Any]:
                if not mount_fail_once["done"]:
                    mount_fail_once["done"] = True
                    raise SlotRefusalError("slot_mount_failed", "simulated transient mount error")
                return orig_install2(bundle_path, **kw)

            monkeypatch.setattr(sw2, "install", _fail_mount_once)
            d_mnt = upd_apply.run_apply(a_env2)
            assert d_mnt["phase"] == "idle"
            assert d_mnt["reason"] == "install_failed"
            assert (
                upd_state.read_client_state(a_env2.client_state_path).failed_install_bundles == {}
            )

            d_mnt_ok = upd_apply.run_apply(a_env2)
            assert d_mnt_ok["phase"] == "trial"
            assert d_mnt_ok["reason"] == "activated"
            assert h2.boot_backend.tryboot_armed is True

            # 3. Permanent refusal (platform_mismatch) stays remembered and skips re-install.
            st3 = _setup_station(
                tmp_path / "sub3",
                pki=pki,
                base_url=srv.base_url,
                window="11:00-14:00",
                timezone="UTC",
            )
            h3 = st3["harness"]
            sw3 = h3.make_switcher()
            f_env3 = upd_fetch.FetchEnvironment(
                spool_dir=st3["spool_dir"],
                models_dir=h3.models_dir,
                keyring_path=h3.keyring_path,
                update_env_path=st3["update_env"],
                station_id_path=st3["station_id_path"],
                running_release=lambda: "0.13.0+11111111",
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            assert upd_fetch.run_fetch(f_env3).bundle_ready is True
            a_env3 = upd_apply.ApplyEnvironment(
                switcher=sw3,
                data_dir=h3.data_dir,
                spool_dir=st3["spool_dir"],
                run_dir=st3["upd_run_dir"],
                update_env_path=st3["update_env"],
                station_id_path=st3["station_id_path"],
                keyring_path=h3.keyring_path,
                now_utc=lambda: t0,
                is_clock_synced=lambda: True,
                model_owner_uid=None,
                model_owner_gid=None,
            )
            perm_calls = 0

            def _perm_fail(_bundle_path: Path, **_kw: Any) -> dict[str, Any]:
                nonlocal perm_calls
                perm_calls += 1
                raise SlotRefusalError("platform_mismatch", "bundle platform wrong")

            monkeypatch.setattr(sw3, "install", _perm_fail)
            d_perm1 = upd_apply.run_apply(a_env3)
            assert d_perm1["phase"] == "failed"
            assert d_perm1["reason"] == "install_failed"
            assert perm_calls == 1
            assert (
                len(upd_state.read_client_state(a_env3.client_state_path).failed_install_bundles)
                == 1
            )

            d_perm2 = upd_apply.run_apply(a_env3)
            assert d_perm2["phase"] == "failed"
            assert d_perm2["reason"] == "install_failed"
            assert perm_calls == 1

            # 4. C2 addition: non-blocking Apply lock protects staging/state; retry refuses plainly.
            assert "apply_lock_busy" in upd_judge.VALID_REASONS
            assert a_env3.apply_lock_path == st3["upd_run_dir"] / "apply.lock"
            a_env3.staging_dir.mkdir(parents=True, exist_ok=True)
            active_staged = a_env3.staging_dir / "active-run.slot.tar"
            active_staged.write_bytes(b"IN-FLIGHT-STAGED-BUNDLE")
            state_before = a_env3.client_state_path.read_bytes()
            status_before = a_env3.status_path.read_bytes()
            common3 = [
                "--data-dir",
                str(h3.data_dir),
                "--spool-dir",
                str(st3["spool_dir"]),
                "--run-dir",
                str(st3["upd_run_dir"]),
                "--update-env",
                str(st3["update_env"]),
                "--station-id-file",
                str(st3["station_id_path"]),
                "--keyring",
                str(h3.keyring_path),
            ]
            a_env3.apply_lock_path.parent.mkdir(parents=True, exist_ok=True)
            alock_fd = os.open(a_env3.apply_lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(alock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                capsys.readouterr()
                rc_apply = upd_cli.main(
                    ["--json", *common3, "apply"],
                    euid=0,
                    apply_env_factory=lambda _a: a_env3,
                )
                out_apply = json.loads(capsys.readouterr().out)
                assert rc_apply == 0
                assert out_apply["reason"] == "apply_lock_busy"
                assert active_staged.read_bytes() == b"IN-FLIGHT-STAGED-BUNDLE"
                assert a_env3.client_state_path.read_bytes() == state_before
                assert a_env3.status_path.read_bytes() == status_before

                rc_retry = upd_cli.main(
                    ["--json", *common3, "retry"],
                    euid=0,
                    apply_env_factory=lambda _a: a_env3,
                )
                retry_io = capsys.readouterr()
                assert rc_retry == 1
                assert "lock" in retry_io.err.lower() or "progress" in retry_io.err.lower()
                assert a_env3.client_state_path.read_bytes() == state_before
                assert a_env3.status_path.read_bytes() == status_before
            finally:
                fcntl.flock(alock_fd, fcntl.LOCK_UN)
                os.close(alock_fd)

            rc_retry_ok = upd_cli.main(
                ["--json", *common3, "retry"],
                euid=0,
                apply_env_factory=lambda _a: a_env3,
            )
            assert rc_retry_ok == 0
            assert (
                upd_state.read_client_state(a_env3.client_state_path).failed_install_bundles == {}
            )

    @pytest.mark.parametrize(
        ("code", "phase", "remembered"),
        [
            ("certificate_not_yet_valid", "idle", False),
            ("keyring_missing", "idle", False),
            ("signature_invalid", "failed", True),
        ],
    )
    def test_c2_verification_failures_stick_only_when_inherent_to_the_bundle(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        code: str,
        phase: str,
        remembered: bool,
    ) -> None:
        """A bundle check that time or the station can heal is tried again on the next run."""
        import update_channel
        from silvasonic_slot.bundle import BundleVerificationError

        pki = _make_pki(tmp_path / "pki")
        bundle = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )
        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path / "station",
                pki=pki,
                base_url=srv.base_url,
                window="11:00-14:00",
                timezone="UTC",
            )
            harness = st["harness"]
            fetched = upd_fetch.run_fetch(
                upd_fetch.FetchEnvironment(
                    spool_dir=st["spool_dir"],
                    models_dir=harness.models_dir,
                    keyring_path=harness.keyring_path,
                    update_env_path=st["update_env"],
                    station_id_path=st["station_id_path"],
                    running_release=lambda: "0.13.0+11111111",
                    now_utc=lambda: t0,
                    is_clock_synced=lambda: True,
                    is_metered=lambda: False,
                    disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                    sleep=lambda _s: None,
                )
            )
            assert fetched.bundle_ready is True
        env = upd_apply.ApplyEnvironment(
            switcher=harness.make_switcher(),
            data_dir=harness.data_dir,
            spool_dir=st["spool_dir"],
            run_dir=st["upd_run_dir"],
            update_env_path=st["update_env"],
            station_id_path=st["station_id_path"],
            keyring_path=harness.keyring_path,
            now_utc=lambda: t0,
            is_clock_synced=lambda: True,
            disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
            model_owner_uid=None,
            model_owner_gid=None,
        )

        def _refuse(*_a: Any, **_kw: Any) -> Any:
            raise BundleVerificationError(code, "simulated")

        with monkeypatch.context() as patched:
            patched.setattr(upd_apply, "verify_and_read_bundle", _refuse)
            doc = upd_apply.run_apply(env)
        assert (doc["phase"], doc["reason"]) == (phase, "bundle_invalid")
        kept = upd_state.read_client_state(env.client_state_path).failed_install_bundles
        assert bool(kept) is remembered

        doc = upd_apply.run_apply(env)
        assert harness.boot_backend.tryboot_armed is not remembered, doc

    @pytest.mark.timeout(20)
    def test_fifo_in_spool_or_model_tree_is_refused_without_blocking(self, tmp_path: Path) -> None:
        """Opening a FIFO for reading would hold Apply and its lock until the unit times out."""
        from silvasonic_slot.bundle import ModelSpec

        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        with pytest.raises(upd_apply.ApplySpoolError) as exc:
            upd_apply._read_spool_regular_bytes(fifo, max_bytes=10)
        assert exc.value.reason == "spool_invalid"
        with pytest.raises(upd_apply.ApplySpoolError) as exc:
            upd_apply.stage_verified_file_from_spool(
                fifo, tmp_path / "out", expected_size=None, expected_sha256="0" * 64, mode=0o600
            )
        assert exc.value.reason == "spool_invalid"
        (tmp_path / "models").mkdir()
        os.mkfifo(tmp_path / "models" / "m.onnx")
        with pytest.raises(upd_apply.ApplySpoolError) as exc:
            upd_apply.install_spooled_models(
                (ModelSpec(id="m", path="m.onnx", sha256="0" * 64, size_bytes=1),),
                spool_dir=tmp_path,
                models_dir=tmp_path / "models",
                owner_uid=None,
                owner_gid=None,
            )
        assert exc.value.reason == "model_path_conflict"

    def test_c3_operator_rollback_blocks_rearm_and_normal_update_adds_nothing(
        self, tmp_path: Path
    ) -> None:
        """C3: operator rollback marks old release failed; normal confirmed adds nothing."""
        import update_channel

        assert "operator_rollback" in upd_judge.VALID_REASONS

        pki = _make_pki(tmp_path / "pki")
        b2 = _build_signed_bundle(
            tmp_path / "b2", release="0.14.0+22222222", key=pki["key"], cert=pki["cert"]
        )
        b3 = _build_signed_bundle(
            tmp_path / "b3", release="0.15.0+33333333", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        t0 = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b2,
            channel="stable",
            percent=100,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=t0,
        )

        with _LoopbackUpdateServer(tree) as srv:
            st = _setup_station(
                tmp_path, pki=pki, base_url=srv.base_url, window="11:00-14:00", timezone="UTC"
            )
            h = st["harness"]
            sw = h.make_switcher()
            clock: dict[str, Any] = {"now": t0}
            rel: dict[str, str] = {"r": "0.13.0+11111111"}

            f_env = upd_fetch.FetchEnvironment(
                spool_dir=st["spool_dir"],
                models_dir=h.models_dir,
                keyring_path=h.keyring_path,
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                running_release=lambda: rel["r"],
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                is_metered=lambda: False,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                sleep=lambda _s: None,
            )
            a_env = upd_apply.ApplyEnvironment(
                switcher=sw,
                data_dir=h.data_dir,
                spool_dir=st["spool_dir"],
                run_dir=st["upd_run_dir"],
                update_env_path=st["update_env"],
                station_id_path=st["station_id_path"],
                keyring_path=h.keyring_path,
                now_utc=lambda: clock["now"],
                is_clock_synced=lambda: True,
                disk_usage=lambda _p: (100 * 1024**3, 50 * 1024**3),
                model_owner_uid=None,
                model_owner_gid=None,
            )

            # 1. Normal update 0.13.0 -> 0.14.0 confirmed: failed_releases MUST stay empty.
            assert upd_fetch.run_fetch(f_env).bundle_ready is True
            d1 = upd_apply.run_apply(a_env)
            assert d1["phase"] == "trial" and d1["reason"] == "activated"
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
            rel["r"] = "0.14.0+22222222"
            assert sw.confirm()["result"] == "confirmed"
            clock["now"] = t0 + dt.timedelta(minutes=20)
            d_normal = upd_apply.run_apply(a_env)
            assert d_normal["reason"] == "up_to_date"
            cs_normal = upd_state.read_client_state(a_env.client_state_path)
            assert cs_normal.failed_releases == {}

            # 2. Operator rolls back 0.14.0 -> 0.13.0 and confirms: next Apply refuses 0.14.0!
            sw.rollback()
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
            rel["r"] = "0.13.0+11111111"
            assert sw.confirm()["result"] == "confirmed"

            clock["now"] = t0 + dt.timedelta(minutes=60)
            upd_fetch.run_fetch(f_env, bypass_backoff=True)
            d_after_rb = upd_apply.run_apply(a_env)
            assert d_after_rb["phase"] == "failed"
            assert d_after_rb["reason"] == "release_failed_previously"
            assert h.boot_backend.tryboot_armed is False
            cs_rb = upd_state.read_client_state(a_env.client_state_path)
            assert "0.14.0+22222222" in cs_rb.failed_releases
            rec_rb = cs_rb.failed_releases["0.14.0+22222222"]
            assert rec_rb.reason == "operator_rollback"
            assert rec_rb.repair_no_recorder_only is False

            # 3. R6b (24 h uninterrupted healthy recording) MUST NOT clear operator_rollback.
            for hrs in (6, 12, 18, 24, 30):
                upd_apply.update_recording_timers(
                    cs_rb,
                    sw,
                    now_utc=clock["now"] + dt.timedelta(hours=hrs),
                    clock_synced=True,
                )
            assert "0.14.0+22222222" in cs_rb.failed_releases

            # 4. A higher release (0.15.0) IS accepted and armed without needing retry.
            t_next = t0 + dt.timedelta(days=1)
            clock["now"] = t_next
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b3,
                channel="stable",
                percent=100,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=t_next,
            )
            assert upd_fetch.run_fetch(f_env, bypass_backoff=True).bundle_ready is True
            d_higher = upd_apply.run_apply(a_env)
            assert d_higher["phase"] == "trial"
            assert d_higher["reason"] == "activated"
            assert h.boot_backend.tryboot_armed is True

            # 5. Operator `retry` also clears the operator_rollback record explicitly.
            retry_out = upd_apply.run_retry(a_env, release="0.14.0+22222222")
            assert retry_out["cleared"] == ["0.14.0+22222222"]
            assert (
                "0.14.0+22222222"
                not in upd_state.read_client_state(a_env.client_state_path).failed_releases
            )

    def test_c7_l5_check_starts_apply_once_and_apply_now_uses_unit_marker_and_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """C7 + L5: check starts Apply once; apply --now probes lock and uses 0600 unit marker."""
        run_dir = tmp_path / "run-update"
        run_dir.mkdir()
        spool_dir = tmp_path / "spool"
        spool_dir.mkdir()
        status_doc = upd_state.build_status_document(
            mode="auto",
            channel="stable",
            group="default",
            running_release="0.13.0+11111111",
            offered_release="0.14.0+22222222",
            phase="trial",
            reason="activated",
            percent=None,
            last_check="2027-01-01T12:00:00Z",
            last_success="2027-01-01T12:00:00Z",
            next_window="2027-01-02T11:00:00Z",
        )
        upd_state.write_status_file(run_dir / "status.json", status_doc)

        def _forbid_in_process(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("apply --now / check must never run Apply in-process")

        monkeypatch.setattr(upd_cli, "run_apply", _forbid_in_process)

        # 1. C7: check starts ONLY Apply (Wants= pulls Fetch once) and cleans marker on failure.
        started_c7: list[str] = []
        force_modes: list[int] = []

        def _fail_apply_runner(unit: str) -> int:
            started_c7.append(unit)
            force_modes.append(stat.S_IMODE((run_dir / "force-check").stat().st_mode))
            return 1

        rc_c7_fail = upd_cli.main(
            ["--json", "--run-dir", str(run_dir), "--spool-dir", str(spool_dir), "check"],
            euid=0,
            unit_runner=_fail_apply_runner,
        )
        assert rc_c7_fail == 1
        assert started_c7 == ["silvasonic-update-apply.service"]
        assert force_modes == [0o644]
        assert not (run_dir / "force-check").exists()
        capsys.readouterr()

        # 2. L5: apply --now creates 0600 marker, starts Apply unit, removes marker, prints status.
        started_l5: list[str] = []
        now_modes: list[int] = []

        def _ok_now_runner(unit: str) -> int:
            started_l5.append(unit)
            marker = run_dir / "apply-now"
            assert marker.is_file() and not marker.is_symlink()
            now_modes.append(stat.S_IMODE(marker.stat().st_mode))
            return 0

        rc_now_ok = upd_cli.main(
            ["--json", "--run-dir", str(run_dir), "apply", "--now"],
            euid=0,
            unit_runner=_ok_now_runner,
        )
        out_now = json.loads(capsys.readouterr().out)
        assert rc_now_ok == 0
        assert started_l5 == ["silvasonic-update-apply.service"]
        assert now_modes == [0o600]
        assert not (run_dir / "apply-now").exists()
        assert out_now["phase"] == "trial" and out_now["reason"] == "activated"

        # 3. L5: marker is ALSO removed when the Apply unit fails.
        def _fail_now_runner(_unit: str) -> int:
            assert (run_dir / "apply-now").is_file()
            return 1

        rc_now_fail = upd_cli.main(
            ["--json", "--run-dir", str(run_dir), "apply", "--now"],
            euid=0,
            unit_runner=_fail_now_runner,
        )
        assert rc_now_fail == 1
        assert not (run_dir / "apply-now").exists()
        capsys.readouterr()

        # 4. L5: when apply.lock is held, apply --now starts nothing, tells operator, exits 1.
        lock_path = run_dir / "apply.lock"
        started_busy: list[str] = []
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc_now_busy = upd_cli.main(
                ["--json", "--run-dir", str(run_dir), "apply", "--now"],
                euid=0,
                unit_runner=lambda u: started_busy.append(u) or 0,
            )
            busy_io = capsys.readouterr()
            assert rc_now_busy == 1
            assert started_busy == []
            assert not (run_dir / "apply-now").exists()
            assert "progress" in busy_io.err.lower() or "lock" in busy_io.err.lower()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        # 5. L5: service entrypoint `apply` honours root-only 0600 marker, ignores loose/symlink.
        seen_now: list[bool] = []

        def _capture_run_apply(_env: Any, *, now_override: bool = False) -> dict[str, Any]:
            seen_now.append(now_override)
            return status_doc

        monkeypatch.setattr(upd_cli, "run_apply", _capture_run_apply)
        dummy_env: Any = object()

        # Valid 0600 marker -> now_override=True, once: a marker whose CLI died (SIGHUP) must not
        # let the next timer run activate outside the window.
        marker = run_dir / "apply-now"
        marker.write_text("1\n", encoding="utf-8")
        os.chmod(marker, 0o600)
        assert (
            upd_cli.main(
                ["--json", "--run-dir", str(run_dir), "apply"],
                euid=0,
                apply_env_factory=lambda _a: dummy_env,
            )
            == 0
        )
        assert seen_now == [True]
        assert not marker.exists()

        # World-readable 0644 marker -> refused (now_override=False).
        marker.write_text("1\n", encoding="utf-8")
        os.chmod(marker, 0o644)
        assert (
            upd_cli.main(
                ["--json", "--run-dir", str(run_dir), "apply"],
                euid=0,
                apply_env_factory=lambda _a: dummy_env,
            )
            == 0
        )
        assert seen_now == [True, False]
        marker.unlink(missing_ok=True)

        # Symlinked marker -> refused (now_override=False).
        target = tmp_path / "sym-target"
        target.write_text("1\n", encoding="utf-8")
        os.chmod(target, 0o600)
        marker.symlink_to(target)
        assert (
            upd_cli.main(
                ["--json", "--run-dir", str(run_dir), "apply"],
                euid=0,
                apply_env_factory=lambda _a: dummy_env,
            )
            == 0
        )
        assert seen_now == [True, False, False]

    def test_c5_pending_finalize_has_no_duplicate_field_declarations(self) -> None:
        """C5: PendingFinalize in silvasonic_slot/state.py declares each field once."""
        import ast

        src = (SLOT_LIB / "silvasonic_slot" / "state.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        pf_cls = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "PendingFinalize"
        )
        field_names = [
            stmt.target.id
            for stmt in pf_cls.body
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        ]
        assert len(field_names) == len(set(field_names)), (
            f"duplicate field declaration in PendingFinalize: {field_names}"
        )
        assert field_names.count("repair") == 1

    def test_c6_sample_gap_tolerance_is_ten_hours(self, tmp_path: Path) -> None:
        """C6: _MAX_CONTINUOUS_SAMPLE_GAP is 10 h so slow Fetch + jitter does not reset 24 h."""
        gap = upd_apply._MAX_CONTINUOUS_SAMPLE_GAP
        assert gap == dt.timedelta(hours=10)

        h = _make_harness(tmp_path)
        h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)
        sw = h.make_switcher()
        t0 = dt.datetime(2027, 2, 1, 0, 0, 0, tzinfo=dt.UTC)
        cs = upd_state.ClientState()

        # 8h 5m ticks (6h period + 1h jitter + 1h Fetch timeout) MUST preserve the 24h streak.
        upd_apply.update_recording_timers(cs, sw, now_utc=t0, clock_synced=True)
        first_since = cs.recording_unmet_since
        assert first_since is not None
        upd_apply.update_recording_timers(
            cs, sw, now_utc=t0 + dt.timedelta(hours=8, minutes=5), clock_synced=True
        )
        assert cs.recording_unmet_since == first_since
        upd_apply.update_recording_timers(
            cs, sw, now_utc=t0 + dt.timedelta(hours=16, minutes=10), clock_synced=True
        )
        assert cs.recording_unmet_since == first_since
        _rec, _why, eligible = upd_apply.update_recording_timers(
            cs, sw, now_utc=t0 + dt.timedelta(hours=24, minutes=15), clock_synced=True
        )
        assert eligible is True

        # A gap > 10h resets the uninterrupted streak.
        cs_reset = upd_state.ClientState()
        upd_apply.update_recording_timers(cs_reset, sw, now_utc=t0, clock_synced=True)
        t_late = t0 + dt.timedelta(hours=10, minutes=5)
        upd_apply.update_recording_timers(cs_reset, sw, now_utc=t_late, clock_synced=True)
        assert cs_reset.recording_unmet_since == slot_state.utc_now_iso(t_late)

    def test_l8_update_units_refuse_start_limit_action_and_non_shutdown_before(
        self, tmp_path: Path
    ) -> None:
        """L8: parsed unit check refuses StartLimitAction!=none and Before!=shutdown.target."""
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image
        from silvasonic_slot import units as slot_units

        def _make_root(name: str) -> Path:
            r = tmp_path / name
            shutil.copytree(ROOT / "deploy" / "slot", r, symlinks=True)
            (r / "etc" / "passwd").write_text(
                "silvasonic-update-fetch:x:454:454::/nonexistent:/usr/sbin/nologin\n",
                encoding="utf-8",
            )
            (r / "etc" / "group").write_text("silvasonic-update-fetch:x:454:\n", encoding="utf-8")
            return r

        def _both_catch(r: Path, keyword: str) -> None:
            bi_errs = build_image.check_root_static(r, arch="arm64", check_fstab_generator=False)
            su_errs = slot_units.validate_slot_root_units(r)
            assert any(keyword.lower() in e.lower() for e in bi_errs), (
                f"build_image missed {keyword}: {bi_errs}"
            )
            assert any(keyword.lower() in e.lower() for e in su_errs), (
                f"units.py missed {keyword}: {su_errs}"
            )

        # 1. StartLimitAction=reboot in unit file.
        r1 = _make_root("l8-start-limit-unit")
        p1 = r1 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p1.write_text(
            p1.read_text("utf-8").replace("[Unit]\n", "[Unit]\nStartLimitAction=reboot\n"),
            encoding="utf-8",
        )
        _both_catch(r1, "StartLimitAction")

        # 2. StartLimitAction=reboot-force in drop-in.
        r2 = _make_root("l8-start-limit-dropin")
        d2 = r2 / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service.d"
        d2.mkdir()
        (d2 / "99-limit.conf").write_text("[Unit]\nStartLimitAction=reboot-force\n", "utf-8")
        _both_catch(r2, "StartLimitAction")

        # 3. Before=sound.target in unit file (not shutdown.target).
        r3 = _make_root("l8-before-sound")
        p3 = r3 / "etc" / "systemd" / "system" / "silvasonic-update-fetch.service"
        p3.write_text(
            p3.read_text("utf-8").replace("[Unit]\n", "[Unit]\nBefore=sound.target\n"),
            encoding="utf-8",
        )
        _both_catch(r3, "Before=sound.target")

        # 4. Before=local-fs.target in drop-in.
        r4 = _make_root("l8-before-dropin")
        d4 = r4 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service.d"
        d4.mkdir()
        (d4 / "99-order.conf").write_text("[Unit]\nBefore=local-fs.target\n", "utf-8")
        _both_catch(r4, "Before=local-fs.target")

        # 5. StartLimitAction=none and Before=shutdown.target ARE allowed.
        r5 = _make_root("l8-allowed")
        p5 = r5 / "etc" / "systemd" / "system" / "silvasonic-update-apply.service"
        p5.write_text(
            p5.read_text("utf-8").replace(
                "[Unit]\n", "[Unit]\nStartLimitAction=none\nBefore=shutdown.target\n"
            ),
            encoding="utf-8",
        )
        assert slot_units.validate_update_units_in_root(r5, require_present=True) == []
