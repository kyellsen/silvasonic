"""Unit and end-to-end tests for ``scripts/update_channel.py`` (ADR-0044 §6, R3 & R5)."""

from __future__ import annotations

import base64
import datetime as dt
import fcntl
import io
import json
import secrets
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_LIB = ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))


def _make_self_signed(
    out_dir: Path,
    *,
    cn: str = "Silvasonic Legacy Self-Signed",
    days: int = 730,
) -> tuple[Path, Path]:
    """Create a throwaway ECDSA P-256 self-signed key and cert."""
    out_dir.mkdir(parents=True, exist_ok=True)
    key = out_dir / "self.key.pem"
    cert = out_dir / "self.cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-noenc",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            str(days),
            "-subj",
            f"/CN={cn}",
        ],
        check=True,
        capture_output=True,
    )
    return key, cert


def _issue_intermediate_and_leaf(
    root_dir: Path,
    out_dir: Path,
    *,
    days: int = 730,
) -> tuple[Path, Path, Path]:
    """Issue an intermediate CA (``CA:TRUE, pathlen:0``) and leaf signer from ``root_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    root_key = root_dir / "root.key.pem"
    root_cert = root_dir / "root.cert.pem"

    inter_key = out_dir / "inter.key.pem"
    inter_csr = out_dir / "inter.csr.pem"
    inter_cert = out_dir / "inter.cert.pem"
    inter_ext = out_dir / "inter.ext"
    inter_ext.write_text(
        "[v3_inter]\n"
        "basicConstraints = critical, CA:TRUE, pathlen:0\n"
        "keyUsage = critical, keyCertSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-384",
            "-noenc",
            "-keyout",
            str(inter_key),
            "-out",
            str(inter_csr),
            "-subj",
            "/CN=Silvasonic Test Intermediate CA",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(inter_csr),
            "-CA",
            str(root_cert),
            "-CAkey",
            str(root_key),
            "-set_serial",
            hex(secrets.randbits(126) | (1 << 126)),
            "-days",
            str(days + 365),
            "-sha384",
            "-extfile",
            str(inter_ext),
            "-extensions",
            "v3_inter",
            "-out",
            str(inter_cert),
        ],
        check=True,
        capture_output=True,
    )

    leaf_key = out_dir / "leaf.key.pem"
    leaf_csr = out_dir / "leaf.csr.pem"
    leaf_cert = out_dir / "leaf.cert.pem"
    leaf_ext = out_dir / "leaf.ext"
    leaf_ext.write_text(
        "[v3_leaf]\n"
        "basicConstraints = critical, CA:FALSE\n"
        "keyUsage = critical, digitalSignature\n"
        "extendedKeyUsage = codeSigning\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-noenc",
            "-keyout",
            str(leaf_key),
            "-out",
            str(leaf_csr),
            "-subj",
            "/CN=Silvasonic Intermediate-Issued Signer",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(leaf_csr),
            "-CA",
            str(inter_cert),
            "-CAkey",
            str(inter_key),
            "-set_serial",
            hex(secrets.randbits(126) | (1 << 126)),
            "-days",
            str(days),
            "-sha384",
            "-extfile",
            str(leaf_ext),
            "-extensions",
            "v3_leaf",
            "-out",
            str(leaf_cert),
        ],
        check=True,
        capture_output=True,
    )
    return leaf_key, leaf_cert, inter_cert


def _build_small_bundle(
    work_dir: Path,
    *,
    release: str,
    key: Path,
    cert: Path,
    chain: Path | None = None,
    platform: str = "rpi5-arm64",
    schema_head: int = 9,
    boot_tag: bytes = b"BOOT",
    root_tag: bytes = b"ROOT",
) -> Path:
    import build_slot_bundle

    work_dir.mkdir(parents=True, exist_ok=True)
    boot_img = work_dir / f"boot-{release}.img"
    root_img = work_dir / f"root-{release}.img"
    models_json = work_dir / f"models-{release}.json"
    boot_img.write_bytes(boot_tag * 128)
    root_img.write_bytes(root_tag * 256)
    models_json.write_text("[]", encoding="utf-8")

    out = work_dir / f"silvasonic-{release}-{platform}.slot.tar"
    argv = [
        "--boot-image",
        str(boot_img),
        "--root-image",
        str(root_img),
        "--release",
        release,
        "--platform",
        platform,
        "--schema-head",
        str(schema_head),
        "--models-json",
        str(models_json),
        "--key",
        str(key),
        "--cert",
        str(cert),
        "--output",
        str(out),
    ]
    if chain is not None:
        argv.extend(["--chain", str(chain)])
    rc = build_slot_bundle.main(argv)
    assert rc == 0
    return out


def _make_ca_and_signer(
    base_dir: Path,
    *,
    root_days: int = 7300,
    signer_days: int = 730,
    cn_suffix: str = "primary",
) -> dict[str, Path]:
    import signing_ca

    root_dir = base_dir / f"root-{cn_suffix}"
    signer_dir = base_dir / f"signer-{cn_suffix}"
    keyring_path = base_dir / f"keyring-{cn_suffix}.pem"
    signing_ca._create_root_for_tests(
        root_dir, days=root_days, cn=f"Silvasonic Test Root {cn_suffix}"
    )
    signing_ca.issue_signer(
        root_dir, signer_dir, days=signer_days, cn=f"Silvasonic Test Signer {cn_suffix}"
    )
    signing_ca.update_keyring([root_dir / "root.cert.pem"], keyring_path)
    return {
        "root_dir": root_dir,
        "root_cert": root_dir / "root.cert.pem",
        "key": signer_dir / "signer.key.pem",
        "cert": signer_dir / "signer.cert.pem",
        "keyring": keyring_path,
    }


def _flip_one_byte(data: bytes, idx: int = 10) -> bytes:
    pos = idx % len(data)
    mutated = bytearray(data)
    mutated[pos] ^= 0x01
    return bytes(mutated)


@pytest.mark.unit
class TestUpdateChannelPublisher:
    """R3: publish, wave, pause, resume, refresh, promote, verify, show, prune, lock, crash."""

    def test_publish_wave_pause_resume_refresh_promote_show_prune_lifecycle(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        tree = tmp_path / "tree"
        tree.mkdir()

        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
            root_tag=b"ROOT2",
        )

        # 1. Publish b1 to beta.
        rc = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b1),
                "--channel",
                "beta",
                "--group",
                "canary",
                "--percent",
                "20",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc == 0
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

        # 2. Wave: raise percent -> seq 2; lowering percent refused without --force.
        capsys.readouterr()
        rc_low = update_channel.main(
            [
                "--tree",
                str(tree),
                "wave",
                "--channel",
                "beta",
                "--percent",
                "10",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc_low != 0
        assert "--force" in capsys.readouterr().err

        rc_raise = update_channel.main(
            [
                "--tree",
                str(tree),
                "wave",
                "--channel",
                "beta",
                "--group",
                "canary",
                "--group",
                "field-a",
                "--percent",
                "50",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc_raise == 0

        # Lowering percent succeeds with --force -> seq 3.
        rc_force = update_channel.main(
            [
                "--tree",
                str(tree),
                "wave",
                "--channel",
                "beta",
                "--percent",
                "25",
                "--force",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc_force == 0

        # 3. Pause (seq 4), resume (seq 5), refresh (seq 6).
        for cmd in ("pause", "resume", "refresh"):
            assert (
                update_channel.main(
                    [
                        "--tree",
                        str(tree),
                        cmd,
                        "--channel",
                        "beta",
                        "--key",
                        str(pki["key"]),
                        "--cert",
                        str(pki["cert"]),
                        "--keyring",
                        str(pki["keyring"]),
                    ]
                )
                == 0
            )

        beta_env = json.loads((tree / "v1" / "rpi5-arm64" / "beta.json").read_text("utf-8"))
        beta_payload = json.loads(base64.b64decode(beta_env["payload"]).decode("utf-8"))
        assert beta_payload["sequence"] == 6
        assert beta_payload["rollout"]["paused"] is False
        assert beta_payload["rollout"]["percent"] == 25
        assert beta_payload["rollout"]["groups"] == ["canary", "field-a"]
        bundle_rel_path = beta_payload["bundle"]["path"]

        # 4. Promote beta -> stable reuses the exact same bundle file without copying/rebuilding.
        bundles_before = sorted((tree / "v1" / "rpi5-arm64" / "bundles").iterdir())
        assert len(bundles_before) == 1
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--percent",
                    "10",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        bundles_after = sorted((tree / "v1" / "rpi5-arm64" / "bundles").iterdir())
        assert bundles_after == bundles_before

        stable_env = json.loads((tree / "v1" / "rpi5-arm64" / "stable.json").read_text("utf-8"))
        stable_payload = json.loads(base64.b64decode(stable_env["payload"]).decode("utf-8"))
        assert stable_payload["channel"] == "stable"
        assert stable_payload["sequence"] == 1
        assert stable_payload["bundle"] == beta_payload["bundle"]
        assert stable_payload["bundle"]["path"] == bundle_rel_path

        # 5. Publish newer release b2 to beta -> seq 7; downgrade back to b1 refused unless allowed.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "downgrade" in capsys.readouterr().err.lower()
        # With --allow-downgrade it succeeds (seq 8), then publish b2 again (seq 9) and promote.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--allow-downgrade",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        # 6. Show outputs channels, release, sequence, wave, expires_at, and signer cert end.
        capsys.readouterr()
        assert update_channel.main(["--tree", str(tree), "show"]) == 0
        shown = capsys.readouterr().out
        assert "beta" in shown
        assert "stable" in shown
        assert "0.14.1+22222222" in shown
        assert "seq=9" in shown
        assert "seq=2" in shown
        assert "expires=" in shown
        assert "signer_expires=" in shown

        # 7. Prune: b1 is now unreferenced. Dry run keeps it; --yes removes only b1.
        assert len(list((tree / "v1" / "rpi5-arm64" / "bundles").iterdir())) == 2
        assert update_channel.main(["--tree", str(tree), "prune"]) == 0
        assert len(list((tree / "v1" / "rpi5-arm64" / "bundles").iterdir())) == 2
        assert update_channel.main(["--tree", str(tree), "prune", "--yes"]) == 0
        remaining = list((tree / "v1" / "rpi5-arm64" / "bundles").iterdir())
        assert len(remaining) == 1
        assert "0.14.1" in remaining[0].name
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

    def test_concurrent_runs_kept_apart_by_lock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        tree = tmp_path / "tree"
        tree.mkdir()
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )

        lock_path = tree / ".update-channel.lock"
        with lock_path.open("a+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                rc = update_channel.main(
                    [
                        "--tree",
                        str(tree),
                        "publish",
                        "--bundle",
                        str(b1),
                        "--channel",
                        "beta",
                        "--key",
                        str(pki["key"]),
                        "--cert",
                        str(pki["cert"]),
                        "--keyring",
                        str(pki["keyring"]),
                    ]
                )
                assert rc != 0
                assert "lock" in capsys.readouterr().err.lower()
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def test_kill_between_any_two_steps_leaves_verifiable_tree(self, tmp_path: Path) -> None:
        import update_channel

        class SimulatedCrashError(RuntimeError):
            pass

        pki = _make_ca_and_signer(tmp_path / "pki")
        tree = tmp_path / "tree"
        tree.mkdir()
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
        )

        # First publish normally so the tree holds a live channel.
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b1,
            channel="stable",
            groups=["canary"],
            percent=10,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
        )

        # Kill publish of b2 at every step boundary; tree must always verify cleanly.
        steps = (
            "after_verify_bundle",
            "after_bundle_tmp_write",
            "after_bundle_replace",
            "after_channel_tmp_write",
        )
        for fail_step in steps:
            seen: list[str] = []

            def _hook(step: str, target: str = fail_step, log: list[str] = seen) -> None:
                log.append(step)
                if step == target:
                    raise SimulatedCrashError(f"killed at {step}")

            with pytest.raises(SimulatedCrashError):
                update_channel.publish_bundle(
                    tree=tree,
                    bundle_path=b2,
                    channel="stable",
                    groups=["canary"],
                    percent=10,
                    key_path=pki["key"],
                    cert_path=pki["cert"],
                    keyring_path=pki["keyring"],
                    _step_hook=_hook,
                )
            assert fail_step in seen
            # Even with a leftover half-written dotfile (simulating SIGKILL), verify accepts.
            stray = tree / "v1" / "rpi5-arm64" / ".stable.json.tmp.99999"
            stray.write_bytes(b"{half-written")
            assert (
                update_channel.main(
                    ["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])]
                )
                == 0
            )
            stray.unlink()

    def test_signing_cert_warning_under_180_days_and_refusal_when_expired(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki", signer_days=120)
        tree = tmp_path / "tree"
        tree.mkdir()
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )

        # Signer valid for 120 days (< 180 days): succeeds with warning on stderr.
        capsys.readouterr()
        rc = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b1),
                "--channel",
                "beta",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc == 0
        assert "warning" in capsys.readouterr().err.lower()

        # Expired signing cert (check evaluated at now + 150 days): refused.
        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=150)
        with pytest.raises(update_channel.UpdateChannelError, match="expired"):
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b1,
                channel="beta",
                groups=[],
                percent=0,
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                now_utc=future,
            )

    def test_expired_previous_signer_allows_recovery_with_new_signer(self, tmp_path: Path) -> None:
        """Finding 1: an expired prior signer does not block recovery with a fresh signer."""
        import signing_ca
        import update_channel

        root_dir = tmp_path / "root"
        signer_a_dir = tmp_path / "signer-a"
        signer_b_dir = tmp_path / "signer-b"
        keyring = tmp_path / "keyring.pem"
        signing_ca._create_root_for_tests(root_dir, days=7300)
        signing_ca.issue_signer(root_dir, signer_a_dir, days=100, cn="Signer A")
        signing_ca.issue_signer(root_dir, signer_b_dir, days=900, cn="Signer B")
        signing_ca.update_keyring([root_dir / "root.cert.pem"], keyring)

        key_a, cert_a = signer_a_dir / "signer.key.pem", signer_a_dir / "signer.cert.pem"
        key_b, cert_b = signer_b_dir / "signer.key.pem", signer_b_dir / "signer.cert.pem"

        bundle_a = _build_small_bundle(
            tmp_path / "ba", release="0.14.0+aaaaaaaa", key=key_a, cert=cert_a
        )
        bundle_b = _build_small_bundle(
            tmp_path / "bb",
            release="0.14.1+bbbbbbbb",
            key=key_b,
            cert=cert_b,
            boot_tag=b"BOOTB",
        )

        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC)
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle_a,
            channel="beta",
            percent=10,
            key_path=key_a,
            cert_path=cert_a,
            keyring_path=keyring,
            now_utc=now,
        )
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle_a,
            channel="stable",
            percent=10,
            key_path=key_a,
            cert_path=cert_a,
            keyring_path=keyring,
            now_utc=now,
        )

        # Advance 200 days: signer A is expired, signer B is valid (> 180 days left).
        later = now + dt.timedelta(days=200)

        # Without explicit opt-in, expired prior signer is refused.
        with pytest.raises(update_channel.UpdateChannelError, match="--allow-expired-previous"):
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                paused=True,
                key_path=key_b,
                cert_path=cert_b,
                keyring_path=keyring,
                now_utc=later,
            )

        paused, warnings = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="stable",
            paused=True,
            allow_expired_previous=True,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert paused.sequence == 2
        assert paused.rollout.paused is True
        assert any("bundle" in w.lower() and "expired" in w.lower() for w in warnings)

        resumed, _ = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="stable",
            paused=False,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert resumed.sequence == 3
        assert resumed.rollout.paused is False

        waved, _ = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="stable",
            percent=25,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert waved.sequence == 4
        assert waved.rollout.percent == 25

        refreshed, _ = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="stable",
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert refreshed.sequence == 5

        pub_b, _ = update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle_b,
            channel="beta",
            percent=100,
            allow_expired_previous=True,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert pub_b.sequence == 2
        assert pub_b.release == "0.14.1+bbbbbbbb"

        promoted, _ = update_channel.promote_channel(
            tree=tree,
            platform="rpi5-arm64",
            src_channel="beta",
            dst_channel="stable",
            percent=10,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
        )
        assert promoted.sequence == 6
        assert promoted.release == "0.14.1+bbbbbbbb"

        # Whole tree now verifies cleanly at `later`.
        verified = update_channel.verify_tree(tree=tree, keyring_path=keyring, now_utc=later)
        assert len(verified) == 2

        # Security control: a tampered existing channel file is STILL refused even with opt-in.
        stable_path = tree / "v1" / "rpi5-arm64" / "stable.json"
        env = json.loads(stable_path.read_text("utf-8"))
        tampered_payload = _flip_one_byte(base64.b64decode(env["payload"]))
        stable_path.write_text(
            json.dumps(
                {
                    "payload": base64.b64encode(tampered_payload).decode("ascii"),
                    "signature": env["signature"],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(update_channel.UpdateChannelError, match="CMS signature"):
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                allow_expired_previous=True,
                key_path=key_b,
                cert_path=cert_b,
                keyring_path=keyring,
                now_utc=later,
            )

    def test_publish_and_promote_min_sequence_and_fresh_channel_notice(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Finding 2: fresh channel emits sequence=1 notice and supports --min-sequence."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        # 1. Fresh channel without --min-sequence starts at 1 and warns on stderr.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "beta",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        err = capsys.readouterr().err.lower()
        assert "sequence=1" in err and "--min-sequence" in err

        # 2. Fresh channel with --min-sequence 42 starts at 42.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "nightly",
                    "--min-sequence",
                    "42",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        nightly_env = json.loads((tree / "v1" / "rpi5-arm64" / "nightly.json").read_text("utf-8"))
        nightly_doc = json.loads(base64.b64decode(nightly_env["payload"]).decode("utf-8"))
        assert nightly_doc["sequence"] == 42

        # 3. Republishing with a lower --min-sequence 10 still advances to 43.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "nightly",
                    "--min-sequence",
                    "10",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        nightly_env2 = json.loads((tree / "v1" / "rpi5-arm64" / "nightly.json").read_text("utf-8"))
        nightly_doc2 = json.loads(base64.b64decode(nightly_env2["payload"]).decode("utf-8"))
        assert nightly_doc2["sequence"] == 43

        # 4. Promoting onto a fresh channel with --min-sequence 100 starts at 100.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--min-sequence",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        stable_env = json.loads((tree / "v1" / "rpi5-arm64" / "stable.json").read_text("utf-8"))
        stable_doc = json.loads(base64.b64decode(stable_env["payload"]).decode("utf-8"))
        assert stable_doc["sequence"] == 100

        # 5. --min-sequence 0 is refused.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "beta",
                    "--min-sequence",
                    "0",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "min_sequence" in capsys.readouterr().err.lower()

    def test_publish_and_promote_same_release_guard_wave_lowering(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Finding 4: re-publishing or promoting same release preserves wave and guards lowering."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        def _read_rollout(channel: str) -> dict[str, object]:
            env = json.loads((tree / "v1" / "rpi5-arm64" / f"{channel}.json").read_text("utf-8"))
            doc = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))
            rollout: dict[str, object] = doc["rollout"]
            return rollout

        # Publish b1 to stable at percent=50, groups=["canary"].
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--group",
                    "canary",
                    "--percent",
                    "50",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        # Re-publish same release without --percent/--group: preserves wave.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": ["canary"], "percent": 50, "paused": False}

        # Re-publish same release with explicit lower --percent 10 without --force: refused.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--percent",
                    "10",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "--force" in capsys.readouterr().err

        # Same with --force: allowed.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--percent",
                    "10",
                    "--force",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable")["percent"] == 10

        # Promote same release from beta onto stable (currently at percent=50 after wave).
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "wave",
                    "--channel",
                    "stable",
                    "--percent",
                    "50",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        # Promote same release without --percent preserves existing wave (50, ["canary"]).
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": ["canary"], "percent": 50, "paused": False}

        # Promote same release with lower --percent 10 without --force: refused.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--percent",
                    "10",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "--force" in capsys.readouterr().err

        # Promote same release with --percent 10 --force: allowed.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--percent",
                    "10",
                    "--force",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable")["percent"] == 10

        # Publishing a brand-new release b2 without --percent starts safely at 0, groups=[].
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": [], "percent": 0, "paused": False}

    def test_same_release_publish_and_promote_preserve_paused(self, tmp_path: Path) -> None:
        """Review 2 F1: same-release publish/promote keeps paused=True instead of resuming."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        def _read_rollout(channel: str) -> dict[str, object]:
            env = json.loads((tree / "v1" / "rpi5-arm64" / f"{channel}.json").read_text("utf-8"))
            doc = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))
            rollout: dict[str, object] = doc["rollout"]
            return rollout

        # Publish b1 to beta (100%) and stable (50%), then pause stable.
        for ch, pct in (("beta", 100), ("stable", 50)):
            assert (
                update_channel.main(
                    [
                        "--tree",
                        str(tree),
                        "publish",
                        "--bundle",
                        str(b1),
                        "--channel",
                        ch,
                        "--percent",
                        str(pct),
                        "--key",
                        str(pki["key"]),
                        "--cert",
                        str(pki["cert"]),
                        "--keyring",
                        str(pki["keyring"]),
                    ]
                )
                == 0
            )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "pause",
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": [], "percent": 50, "paused": True}

        # Re-publishing the same release to stable must keep paused=True and percent=50.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": [], "percent": 50, "paused": True}

        # Repeating promote of the same release onto stable must also keep paused=True.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": [], "percent": 50, "paused": True}

        # Publishing a brand-new release b2 onto a paused channel starts with fresh
        # groups/percent (0) but keeps the emergency-brake pause until `resume` (up2 R15a).
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable") == {"groups": [], "percent": 0, "paused": True}

    def test_expired_key_cannot_forge_previous_state_without_explicit_flag(
        self, tmp_path: Path
    ) -> None:
        """Review 2 F2: routine commands refuse an expired prior signer without opt-in."""
        import signing_ca
        import update_channel

        root_dir = tmp_path / "root"
        signer_a_dir = tmp_path / "signer-a"
        signer_b_dir = tmp_path / "signer-b"
        keyring = tmp_path / "keyring.pem"
        signing_ca._create_root_for_tests(root_dir, days=7300)
        signing_ca.issue_signer(root_dir, signer_a_dir, days=100, cn="Expired Signer A")
        signing_ca.issue_signer(root_dir, signer_b_dir, days=900, cn="Live Signer B")
        signing_ca.update_keyring([root_dir / "root.cert.pem"], keyring)

        key_a, cert_a = signer_a_dir / "signer.key.pem", signer_a_dir / "signer.cert.pem"
        key_b, cert_b = signer_b_dir / "signer.key.pem", signer_b_dir / "signer.cert.pem"

        bundle_stable = _build_small_bundle(
            tmp_path / "bs", release="0.14.0+aaaaaaaa", key=key_b, cert=cert_b
        )
        bundle_rc = _build_small_bundle(
            tmp_path / "brc",
            release="0.15.0-rc.1+cccccccc",
            key=key_b,
            cert=cert_b,
            boot_tag=b"RCBOOT",
        )

        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC)
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle_stable,
            channel="stable",
            percent=10,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=now,
        )
        beta_ch, _ = update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle_rc,
            channel="beta",
            percent=100,
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=now,
        )

        # Attacker holding expired signer A's key forges stable.json with published_at=now,
        # sequence=999, pointing to beta's RC bundle at percent=100.
        forged_bytes = update_channel._build_signed_envelope(
            platform="rpi5-arm64",
            channel="stable",
            sequence=999,
            published_at=now,
            expires_at=now + dt.timedelta(days=365),
            release=beta_ch.release,
            schema_head=beta_ch.schema_head,
            bundle_ref=beta_ch.bundle,
            rollout=update_channel.ChannelRollout(groups=(), percent=100, paused=False),
            notes=None,
            key_path=key_a,
            cert_path=cert_a,
            chain_path=None,
            keyring_path=keyring,
            now_utc=now,
            work_parent=tree,
        )
        stable_path = tree / "v1" / "rpi5-arm64" / "stable.json"
        stable_path.write_bytes(forged_bytes)

        # 200 days later, signer A is expired. Routine refresh MUST refuse to adopt it.
        later = now + dt.timedelta(days=200)
        with pytest.raises(update_channel.UpdateChannelError, match="--allow-expired-previous"):
            update_channel.update_channel_state(
                tree=tree,
                platform="rpi5-arm64",
                channel="stable",
                key_path=key_b,
                cert_path=cert_b,
                keyring_path=keyring,
                now_utc=later,
            )
        assert stable_path.read_bytes() == forged_bytes

        # Explicit opt-in allows recovery and emits a warning naming carried-over release & wave.
        recovered, warnings = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="stable",
            key_path=key_b,
            cert_path=cert_b,
            keyring_path=keyring,
            now_utc=later,
            allow_expired_previous=True,
        )
        assert recovered.sequence == 1000
        assert any("0.15.0-rc.1+cccccccc" in w and "percent=100" in w for w in warnings), warnings


@pytest.mark.unit
class TestUpdateTrustAndEndToEnd:
    """R5: full CA -> bundle -> publish -> unchanged station verify, controls, D9, chains."""

    def test_e2e_root_signer_publish_and_unchanged_station_verify_with_extra_cert(
        self, tmp_path: Path
    ) -> None:
        import signing_ca
        import update_channel
        from silvasonic_slot import bundle as slot_bundle

        pki = _make_ca_and_signer(tmp_path / "pki")
        _unrelated_key, unrelated_cert = _make_self_signed(
            tmp_path / "unrelated", cn="Unrelated Self-Signed"
        )
        station_keyring = tmp_path / "station-keyring.pem"
        signing_ca.update_keyring([pki["root_cert"], unrelated_cert], station_keyring)

        built = _build_small_bundle(
            tmp_path / "build", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(built),
                    "--channel",
                    "stable",
                    "--percent",
                    "10",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(station_keyring),
                ]
            )
            == 0
        )

        # Verify with the publisher's verify command and with the station's unchanged reader.
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(station_keyring)])
            == 0
        )
        channel_path = tree / "v1" / "rpi5-arm64" / "stable.json"
        env = json.loads(channel_path.read_text("utf-8"))
        payload = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))
        published_bundle = tree / "v1" / "rpi5-arm64" / payload["bundle"]["path"]

        parsed = slot_bundle.verify_and_read_bundle(published_bundle, keyring_path=station_keyring)
        slot_bundle.verify_bundle_images(published_bundle, parsed)
        assert parsed.release == "0.14.0+12345678"
        assert parsed.platform == "rpi5-arm64"

    def test_controls_foreign_root_expired_missing_root_flipped_bytes_and_sig_swap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import update_channel
        from silvasonic_slot import bundle as slot_bundle

        pki_a = _make_ca_and_signer(tmp_path / "pki-a", cn_suffix="a")
        pki_b = _make_ca_and_signer(tmp_path / "pki-b", cn_suffix="b")
        _u_key, u_cert = _make_self_signed(tmp_path / "no-root", cn="No Root Keyring")

        bundle_a = _build_small_bundle(
            tmp_path / "ba", release="0.14.0+aaaaaaaa", key=pki_a["key"], cert=pki_a["cert"]
        )
        bundle_b = _build_small_bundle(
            tmp_path / "bb", release="0.14.0+bbbbbbbb", key=pki_b["key"], cert=pki_b["cert"]
        )

        # 1. Signer of another root refused by station reader and publisher.
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_foreign:
            slot_bundle.verify_and_read_bundle(bundle_b, keyring_path=pki_a["keyring"])
        assert exc_foreign.value.code == "certificate_untrusted"
        tree = tmp_path / "tree"
        tree.mkdir()
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle_b),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki_b["key"]),
                    "--cert",
                    str(pki_b["cert"]),
                    "--keyring",
                    str(pki_a["keyring"]),
                ]
            )
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

        # Publish valid bundle_a under pki_a.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle_a),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki_a["key"]),
                    "--cert",
                    str(pki_a["cert"]),
                    "--keyring",
                    str(pki_a["keyring"]),
                ]
            )
            == 0
        )

        channel_path = tree / "v1" / "rpi5-arm64" / "stable.json"
        original_channel_bytes = channel_path.read_bytes()
        env = json.loads(original_channel_bytes.decode("utf-8"))
        payload_bytes = base64.b64decode(env["payload"])
        sig_bytes = base64.b64decode(env["signature"])
        payload_doc = json.loads(payload_bytes.decode("utf-8"))
        published_bundle = tree / "v1" / "rpi5-arm64" / payload_doc["bundle"]["path"]
        original_bundle_bytes = published_bundle.read_bytes()

        # 2. Keyring without the root refuses both bundle and channel.
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_noroot:
            slot_bundle.verify_and_read_bundle(published_bundle, keyring_path=u_cert)
        assert exc_noroot.value.code == "certificate_untrusted"
        capsys.readouterr()
        assert update_channel.main(["--tree", str(tree), "verify", "--keyring", str(u_cert)]) != 0
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

        # 3. Expired signer refused (checked past signer expiry).
        past_expiry = dt.datetime.now(dt.UTC) + dt.timedelta(days=800)
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_exp:
            slot_bundle.verify_and_read_bundle(
                published_bundle, keyring_path=pki_a["keyring"], now_utc=past_expiry
            )
        assert exc_exp.value.code == "certificate_expired"
        with pytest.raises(update_channel.UpdateChannelError, match="expired"):
            update_channel.verify_channel_envelope(
                original_channel_bytes,
                keyring_path=pki_a["keyring"],
                expected_platform="rpi5-arm64",
                expected_channel="stable",
                now_utc=past_expiry,
            )

        # 4. One flipped byte in payload -> refused.
        bad_payload_env = {
            "payload": base64.b64encode(_flip_one_byte(payload_bytes)).decode("ascii"),
            "signature": env["signature"],
        }
        channel_path.write_text(json.dumps(bad_payload_env), encoding="utf-8")
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

        # 5. One flipped byte in signature -> refused.
        bad_sig_env = {
            "payload": env["payload"],
            "signature": base64.b64encode(_flip_one_byte(sig_bytes)).decode("ascii"),
        }
        channel_path.write_text(json.dumps(bad_sig_env), encoding="utf-8")
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

        # 6. Bundle manifest's signature put into a channel envelope -> refused
        #    (both paired with channel payload and paired with bundle manifest bytes).
        with tarfile.open(published_bundle, "r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            cms_fh = tf.extractfile("manifest.json.cms")
            assert mf_fh is not None and cms_fh is not None
            bundle_manifest_bytes = mf_fh.read()
            bundle_cms_bytes = cms_fh.read()

        swapped_sig_env = {
            "payload": env["payload"],
            "signature": base64.b64encode(bundle_cms_bytes).decode("ascii"),
        }
        channel_path.write_text(json.dumps(swapped_sig_env), encoding="utf-8")
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

        bundle_as_channel_env = {
            "payload": base64.b64encode(bundle_manifest_bytes).decode("ascii"),
            "signature": base64.b64encode(bundle_cms_bytes).decode("ascii"),
        }
        channel_path.write_text(json.dumps(bundle_as_channel_env), encoding="utf-8")
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            != 0
        )
        assert "kind" in capsys.readouterr().err.lower()

        # Restore channel, flip one byte in trailing tar padding -> whole-file SHA-256 mismatch.
        channel_path.write_bytes(original_channel_bytes)
        published_bundle.write_bytes(
            _flip_one_byte(original_bundle_bytes, idx=len(original_bundle_bytes) - 1)
        )
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            != 0
        )
        assert "bundle sha-256 mismatch" in capsys.readouterr().err.lower()

        # Restore bundle -> verify passes again.
        published_bundle.write_bytes(original_bundle_bytes)
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki_a["keyring"])])
            == 0
        )

    def test_bidirectional_document_confusion_refused(self, tmp_path: Path) -> None:
        """Signed channel as bundle manifest AND signed bundle manifest as channel both fail."""
        import update_channel
        from silvasonic_slot import bundle as slot_bundle

        pki = _make_ca_and_signer(tmp_path / "pki")
        bundle = _build_small_bundle(
            tmp_path / "b", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        env = json.loads((tree / "v1" / "rpi5-arm64" / "stable.json").read_text("utf-8"))
        chan_payload = base64.b64decode(env["payload"])
        chan_sig = base64.b64decode(env["signature"])

        # Direction 1: signed channel payload + its valid CMS signature stuffed into a bundle.
        fake_bundle = tmp_path / "channel-in-bundle.slot.tar"
        with tarfile.open(bundle, "r:") as src, tarfile.open(fake_bundle, "w:") as dst:
            for name, raw in (("manifest.json", chan_payload), ("manifest.json.cms", chan_sig)):
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                dst.addfile(info, io.BytesIO(raw))
            for name in ("boot.img.zst", "root.img.zst"):
                member = src.getmember(name)
                fh = src.extractfile(member)
                assert fh is not None
                dst.addfile(member, fh)

        with pytest.raises(slot_bundle.BundleVerificationError) as exc_info:
            slot_bundle.verify_and_read_bundle(fake_bundle, keyring_path=pki["keyring"])
        assert exc_info.value.code == "manifest_invalid"

        # Direction 2: signed bundle manifest offered as a channel envelope (refused by kind).
        with tarfile.open(bundle, "r:") as tf:
            mf = tf.extractfile("manifest.json")
            cms = tf.extractfile("manifest.json.cms")
            assert mf is not None and cms is not None
            mf_bytes = mf.read()
            cms_bytes = cms.read()

        raw_env = json.dumps(
            {
                "payload": base64.b64encode(mf_bytes).decode("ascii"),
                "signature": base64.b64encode(cms_bytes).decode("ascii"),
            }
        ).encode("utf-8")
        with pytest.raises(update_channel.UpdateChannelError, match="kind"):
            update_channel.verify_channel_envelope(
                raw_env,
                keyring_path=pki["keyring"],
                expected_platform="rpi5-arm64",
                expected_channel="stable",
            )

    def test_d9_trust_transition_across_three_keyring_stages(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """D9: old-only -> old+root -> root-only keyring transition."""
        import signing_ca
        import update_channel
        from silvasonic_slot import bundle as slot_bundle

        legacy_key, legacy_cert = _make_self_signed(tmp_path / "legacy", cn="Silvasonic Today Cert")
        new_pki = _make_ca_and_signer(tmp_path / "new-pki")

        kr_old_only = tmp_path / "kr-old-only.pem"
        kr_transition = tmp_path / "kr-transition.pem"
        kr_root_only = tmp_path / "kr-root-only.pem"
        signing_ca.update_keyring([legacy_cert], kr_old_only)
        signing_ca.update_keyring([legacy_cert, new_pki["root_cert"]], kr_transition)
        signing_ca.update_keyring([new_pki["root_cert"]], kr_root_only)

        bundle_old = _build_small_bundle(
            tmp_path / "b-old", release="0.14.0+10000000", key=legacy_key, cert=legacy_cert
        )
        bundle_new = _build_small_bundle(
            tmp_path / "b-new",
            release="0.14.1+20000000",
            key=new_pki["key"],
            cert=new_pki["cert"],
        )

        # Stage 1: old-only station accepts old-key bundle, refuses new-signer bundle.
        assert (
            slot_bundle.verify_and_read_bundle(bundle_old, keyring_path=kr_old_only).release
            == "0.14.0+10000000"
        )
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_stage1:
            slot_bundle.verify_and_read_bundle(bundle_new, keyring_path=kr_old_only)
        assert exc_stage1.value.code == "certificate_untrusted"

        # Stage 2: transition keyring (old + root) accepts BOTH.
        assert (
            slot_bundle.verify_and_read_bundle(bundle_old, keyring_path=kr_transition).release
            == "0.14.0+10000000"
        )
        assert (
            slot_bundle.verify_and_read_bundle(bundle_new, keyring_path=kr_transition).release
            == "0.14.1+20000000"
        )

        # Stage 3: root-only keyring refuses old-key bundle, accepts new-signer bundle.
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_stage3:
            slot_bundle.verify_and_read_bundle(bundle_old, keyring_path=kr_root_only)
        assert exc_stage3.value.code == "certificate_untrusted"
        assert (
            slot_bundle.verify_and_read_bundle(bundle_new, keyring_path=kr_root_only).release
            == "0.14.1+20000000"
        )

        # Also verify channel publication works under transition and root-only keyrings.
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle_new),
                    "--channel",
                    "stable",
                    "--key",
                    str(new_pki["key"]),
                    "--cert",
                    str(new_pki["cert"]),
                    "--keyring",
                    str(kr_transition),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(kr_root_only)])
            == 0
        )
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(kr_old_only)]) != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

    def test_intermediate_ca_chain_verifies_with_chain_and_fails_without_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """D6 & R5: root (pathlen:1) -> intermediate -> signer works with --chain, fails without."""
        import update_channel
        from silvasonic_slot import bundle as slot_bundle

        pki = _make_ca_and_signer(tmp_path / "pki")
        leaf_key, leaf_cert, inter_cert = _issue_intermediate_and_leaf(
            pki["root_dir"], tmp_path / "inter"
        )

        bundle_with_chain = _build_small_bundle(
            tmp_path / "with-chain",
            release="0.15.0+cccccccc",
            key=leaf_key,
            cert=leaf_cert,
            chain=inter_cert,
        )
        bundle_no_chain = _build_small_bundle(
            tmp_path / "no-chain",
            release="0.15.0+cccccccc",
            key=leaf_key,
            cert=leaf_cert,
            chain=None,
        )

        # Station's unchanged reader verifies with embedded intermediate, refuses without it.
        parsed = slot_bundle.verify_and_read_bundle(bundle_with_chain, keyring_path=pki["keyring"])
        assert parsed.release == "0.15.0+cccccccc"
        with pytest.raises(slot_bundle.BundleVerificationError) as exc_no_chain:
            slot_bundle.verify_and_read_bundle(bundle_no_chain, keyring_path=pki["keyring"])
        assert exc_no_chain.value.code == "certificate_untrusted"

        # Publisher with --chain succeeds and tree verifies against root-only keyring.
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle_with_chain),
                    "--channel",
                    "stable",
                    "--key",
                    str(leaf_key),
                    "--cert",
                    str(leaf_cert),
                    "--chain",
                    str(inter_cert),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

        # Publisher without --chain is refused because self-verify against root keyring fails.
        tree_bad = tmp_path / "tree-bad"
        tree_bad.mkdir()
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree_bad),
                    "publish",
                    "--bundle",
                    str(bundle_with_chain),
                    "--channel",
                    "stable",
                    "--key",
                    str(leaf_key),
                    "--cert",
                    str(leaf_cert),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()
        assert not (tree_bad / "v1" / "rpi5-arm64" / "stable.json").exists()

    def test_cross_channel_substitution_corrupt_image_and_expired_channel(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """D3/D4/R3: channel/platform mismatch, corrupt bundle image, and expiry checks."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        bundle = _build_small_bundle(
            tmp_path / "b", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )

        # 1. Corrupt compressed image inside bundle -> publish refuses before touching tree.
        corrupt_bundle = tmp_path / "corrupt-root.slot.tar"
        with tarfile.open(bundle, "r:") as src, tarfile.open(corrupt_bundle, "w:") as dst:
            for member in src.getmembers():
                fh = src.extractfile(member)
                assert fh is not None
                data = fh.read()
                if member.name == "root.img.zst":
                    data = _flip_one_byte(data, idx=len(data) - 1)
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                dst.addfile(info, io.BytesIO(data))

        tree = tmp_path / "tree"
        tree.mkdir()
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(corrupt_bundle),
                    "--channel",
                    "beta",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        err_corrupt = capsys.readouterr().err.lower()
        assert "root.img.zst" in err_corrupt
        assert not (tree / "v1" / "rpi5-arm64" / "beta.json").exists()

        # 2. Publish valid bundle to beta; copying beta.json to stable.json is refused by verify.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle),
                    "--channel",
                    "beta",
                    "--days",
                    "30",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        beta_file = tree / "v1" / "rpi5-arm64" / "beta.json"
        spoofed_stable = tree / "v1" / "rpi5-arm64" / "stable.json"
        spoofed_stable.write_bytes(beta_file.read_bytes())
        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            != 0
        )
        assert "does not match expected 'stable'" in capsys.readouterr().err
        spoofed_stable.unlink()

        # 3. Expired channel: verify_channel_envelope reports expired=True; verify_tree refuses.
        after_expiry = dt.datetime.now(dt.UTC) + dt.timedelta(days=45)
        parsed = update_channel.verify_channel_envelope(
            beta_file.read_bytes(),
            keyring_path=pki["keyring"],
            expected_platform="rpi5-arm64",
            expected_channel="beta",
            now_utc=after_expiry,
            allow_expired=True,
        )
        assert parsed.expired is True
        with pytest.raises(update_channel.UpdateChannelError, match="expired"):
            update_channel.verify_tree(tree=tree, keyring_path=pki["keyring"], now_utc=after_expiry)

        # Refresh at after_expiry produces sequence 2 with fresh expiry that passes verify_tree.
        refreshed, _ = update_channel.update_channel_state(
            tree=tree,
            platform="rpi5-arm64",
            channel="beta",
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=after_expiry,
        )
        assert refreshed.sequence == 2
        assert refreshed.expired is False
        assert (
            len(
                update_channel.verify_tree(
                    tree=tree, keyring_path=pki["keyring"], now_utc=after_expiry
                )
            )
            == 1
        )

    def test_show_bundle_signer_and_keyring_check_and_unverified_notice(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Finding 7: show displays bundle_signer_expires, notes unverified, verifies --keyring."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        bundle = _build_small_bundle(
            tmp_path / "b", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(bundle),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        # Without --keyring: prints bundle_signer_expires AND unverified notice on stderr.
        capsys.readouterr()
        assert update_channel.main(["--tree", str(tree), "show"]) == 0
        captured = capsys.readouterr()
        assert "signer_expires=" in captured.out
        assert "bundle_signer_expires=" in captured.out
        assert "unverified" in captured.err.lower()

        # With --keyring: verifies cleanly and emits no unverified notice.
        assert (
            update_channel.main(["--tree", str(tree), "show", "--keyring", str(pki["keyring"])])
            == 0
        )
        captured_v = capsys.readouterr()
        assert "bundle_signer_expires=" in captured_v.out
        assert "unverified" not in captured_v.err.lower()

        # Hand-edited channel refused by show --keyring.
        stable = tree / "v1" / "rpi5-arm64" / "stable.json"
        env = json.loads(stable.read_text("utf-8"))
        doc = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))
        doc["release"] = "9.9.9"
        env["payload"] = base64.b64encode(json.dumps(doc).encode("utf-8")).decode("ascii")
        stable.write_text(json.dumps(env), encoding="utf-8")

        capsys.readouterr()
        assert (
            update_channel.main(["--tree", str(tree), "show", "--keyring", str(pki["keyring"])])
            != 0
        )
        assert "cms signature verification failed" in capsys.readouterr().err.lower()

    def test_show_with_keyring_displays_expired_signer_channel_with_status_mark(
        self, tmp_path: Path
    ) -> None:
        """Review 2 F3: show --keyring still lists an expired-signer channel with a status mark."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki", signer_days=100)
        bundle = _build_small_bundle(
            tmp_path / "b", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC)
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=bundle,
            channel="stable",
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )

        # At now: status=verified.
        live_entries = update_channel.show_tree(tree=tree, keyring_path=pki["keyring"], now_utc=now)
        assert len(live_entries) == 1
        assert live_entries[0].signature_status == "verified"
        assert "status=verified" in update_channel._format_show_entry(live_entries[0])

        # At now + 150d (signer expired): still displayed with status=signer_expired + bundle date.
        later = now + dt.timedelta(days=150)
        exp_entries = update_channel.show_tree(
            tree=tree, keyring_path=pki["keyring"], now_utc=later
        )
        assert len(exp_entries) == 1
        assert exp_entries[0].signature_status == "signer_expired"
        line = update_channel._format_show_entry(exp_entries[0])
        assert "status=signer_expired" in line
        assert "bundle_signer_expires=" in line

        # Tampered channel still refused even after signer expiry.
        stable = tree / "v1" / "rpi5-arm64" / "stable.json"
        env = json.loads(stable.read_text("utf-8"))
        env["payload"] = base64.b64encode(_flip_one_byte(base64.b64decode(env["payload"]))).decode(
            "ascii"
        )
        stable.write_text(json.dumps(env), encoding="utf-8")
        with pytest.raises(update_channel.UpdateChannelError, match="CMS signature"):
            update_channel.show_tree(tree=tree, keyring_path=pki["keyring"], now_utc=later)

    def test_pause_succeeds_without_local_bundle_and_state_commands_accept_min_sequence(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review 2 F4: pause needs no local bundle; state commands accept --min-sequence."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--percent",
                    "25",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        # Refresh with --min-sequence 7 advances sequence to 7.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "refresh",
                    "--channel",
                    "stable",
                    "--min-sequence",
                    "7",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        env7 = json.loads((tree / "v1" / "rpi5-arm64" / "stable.json").read_text("utf-8"))
        doc7 = json.loads(base64.b64decode(env7["payload"]).decode("utf-8"))
        assert doc7["sequence"] == 7

        # Remove the local bundle file (workstation has channel files only).
        bundle_file = tree / "v1" / "rpi5-arm64" / doc7["bundle"]["path"]
        bundle_file.unlink()

        # Emergency pause still succeeds (and honours --min-sequence 20).
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "pause",
                    "--channel",
                    "stable",
                    "--min-sequence",
                    "20",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert "not present locally" in capsys.readouterr().err.lower()
        env20 = json.loads((tree / "v1" / "rpi5-arm64" / "stable.json").read_text("utf-8"))
        doc20 = json.loads(base64.b64decode(env20["payload"]).decode("utf-8"))
        assert doc20["sequence"] == 20
        assert doc20["rollout"]["paused"] is True

        # Non-pause commands (resume/refresh) still refuse when local bundle is missing.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "resume",
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "missing" in capsys.readouterr().err.lower()

    def test_verify_refuses_empty_tree_and_unknown_platform(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Review 2 F5: verify exits non-zero when no channel was checked (empty tree or typo)."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        empty_tree = tmp_path / "empty-tree"
        empty_tree.mkdir()

        # Empty tree without v1/ must fail.
        capsys.readouterr()
        assert (
            update_channel.main(
                ["--tree", str(empty_tree), "verify", "--keyring", str(pki["keyring"])]
            )
            != 0
        )
        assert "no channels" in capsys.readouterr().err.lower()

        # Populated tree queried with a misspelled --platform must fail.
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(empty_tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(empty_tree),
                    "verify",
                    "--platform",
                    "rpi5-arm46",
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        assert "no channels" in capsys.readouterr().err.lower()

    def test_real_sigkill_leaves_verifiable_tree_and_prune_cleans_orphaned_tmp_files(
        self, tmp_path: Path
    ) -> None:
        """Findings 5 & 7: real SIGKILL leaves .tmp files; verify accepts, prune --yes deletes."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b1,
            channel="stable",
            percent=10,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
        )

        # Spawn a real subprocess that SIGKILLs itself right after writing each .tmp file.
        for hook_step in ("after_bundle_tmp_write", "after_channel_tmp_write"):
            code = (
                "import os, signal, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
                "import update_channel; "
                f"target = {hook_step!r}; "
                "update_channel.publish_bundle("
                f"tree=Path({str(tree)!r}), bundle_path=Path({str(b2)!r}), "
                "channel='stable', percent=10, "
                f"key_path=Path({str(pki['key'])!r}), cert_path=Path({str(pki['cert'])!r}), "
                f"keyring_path=Path({str(pki['keyring'])!r}), "
                "_step_hook=lambda s: os.kill(os.getpid(), signal.SIGKILL) "
                "if s == target else None)"
            )
            proc = subprocess.run([sys.executable, "-c", code], capture_output=True, check=False)
            assert proc.returncode != 0

        # Real .tmp.* files remain on disk after SIGKILL; verify still accepts the tree.
        platform_dir = tree / "v1" / "rpi5-arm64"
        tmp_files = list(platform_dir.glob(".*.tmp.*")) + list(
            (platform_dir / "bundles").glob(".*.tmp.*")
        )
        assert len(tmp_files) >= 2
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

        # Dry-run prune lists them without deleting; prune --yes deletes all orphaned .tmp.* files.
        dry = update_channel.prune_tree(tree=tree, yes=False)
        assert all(p in dry for p in tmp_files)
        assert all(p.exists() for p in tmp_files)

        removed = update_channel.prune_tree(tree=tree, yes=True)
        assert all(p in removed for p in tmp_files)
        assert not any(p.exists() for p in tmp_files)
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

    def test_prune_cleans_orphaned_signing_and_verify_temp_dirs(self, tmp_path: Path) -> None:
        """Review 2 Finding 6: prune removes orphaned .uc-sign-* and .uc-verify-* work dirs."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )

        orphan_sign = tree / ".uc-sign-deadbeef"
        orphan_sign.mkdir()
        (orphan_sign / "payload.bin").write_bytes(b"orphaned sign payload")
        orphan_verify = tree / ".uc-verify-cafebabe"
        orphan_verify.mkdir()
        (orphan_verify / "payload.cms").write_bytes(b"orphaned verify sig")

        # Dry run reports both work dirs without removing them.
        dry = update_channel.prune_tree(tree=tree, yes=False)
        assert orphan_sign in dry
        assert orphan_verify in dry
        assert orphan_sign.exists() and orphan_verify.exists()

        # prune --yes removes both directories recursively while keeping live tree and lock intact.
        assert update_channel.main(["--tree", str(tree), "prune", "--yes"]) == 0
        assert not orphan_sign.exists()
        assert not orphan_verify.exists()
        assert (tree / ".update-channel.lock").exists()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

    def test_verify_slot_bundle_validates_models_like_station_reader(self, tmp_path: Path) -> None:
        """Finding 7: verify_slot_bundle rejects malformed or duplicate models entries."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        base_bundle = _build_small_bundle(
            tmp_path / "b", release="0.14.0+12345678", key=pki["key"], cert=pki["cert"]
        )
        with tarfile.open(base_bundle, "r:") as tf:
            mf_fh = tf.extractfile("manifest.json")
            boot_fh = tf.extractfile("boot.img.zst")
            root_fh = tf.extractfile("root.img.zst")
            assert mf_fh is not None and boot_fh is not None and root_fh is not None
            base_manifest = json.loads(mf_fh.read().decode("utf-8"))
            boot_zst = boot_fh.read()
            root_zst = root_fh.read()

        bad_models_cases: list[tuple[str, object]] = [
            ("not_a_list", "nope"),
            (
                "traversal_path",
                [{"id": "m1", "path": "../escape.onnx", "sha256": "a" * 64}],
            ),
            (
                "duplicate_id",
                [
                    {"id": "dup", "path": "a/m1.onnx", "sha256": "a" * 64},
                    {"id": "dup", "path": "a/m2.onnx", "sha256": "b" * 64},
                ],
            ),
            (
                "bad_sha",
                [{"id": "m1", "path": "a/m1.onnx", "sha256": "not-a-sha"}],
            ),
        ]
        for label, bad_models in bad_models_cases:
            doc = {**base_manifest, "models": bad_models}
            mf_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
            sig_bytes = update_channel._sign_cms_bytes(
                mf_bytes, key_path=pki["key"], cert_path=pki["cert"]
            )
            bad_tar = tmp_path / f"bad-models-{label}.slot.tar"
            with tarfile.open(bad_tar, "w:") as dst:
                for name, raw in (
                    ("manifest.json", mf_bytes),
                    ("manifest.json.cms", sig_bytes),
                    ("boot.img.zst", boot_zst),
                    ("root.img.zst", root_zst),
                ):
                    info = tarfile.TarInfo(name=name)
                    info.size = len(raw)
                    dst.addfile(info, io.BytesIO(raw))

            with pytest.raises(update_channel.UpdateChannelError, match="models"):
                update_channel.verify_slot_bundle(bad_tar, keyring_path=pki["keyring"])

    def test_stdlib_channel_validator_agrees_with_contract_examples_and_major_version(
        self,
    ) -> None:
        """Finding 5: stdlib reader matches all contract examples and refuses contract_version 2."""
        import update_channel

        examples_dir = ROOT / "contracts" / "update-channel" / "examples"
        valids = sorted(examples_dir.glob("valid_*.json"))
        invalids = sorted(examples_dir.glob("invalid_*.json"))
        assert len(valids) >= 4 and len(invalids) >= 5

        now = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
        for path in valids:
            doc = json.loads(path.read_text(encoding="utf-8"))
            parsed = update_channel._validate_channel_payload(doc, now_utc=now)
            assert parsed.release == doc["release"], path.name

        for path in invalids:
            doc = json.loads(path.read_text(encoding="utf-8"))
            with pytest.raises(update_channel.UpdateChannelError):
                update_channel._validate_channel_payload(doc, now_utc=now)

        # Higher major version is refused cleanly.
        v2 = json.loads((examples_dir / "valid_stable_channel.json").read_text(encoding="utf-8"))
        v2["contract_version"] = 2
        with pytest.raises(update_channel.UpdateChannelError, match="unsupported"):
            update_channel._validate_channel_payload(v2, now_utc=now)

    def test_publish_and_promote_new_release_onto_paused_channel_keeps_pause(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """up2 R15(a): publishing or promoting another release onto a paused channel keeps pause."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        b2 = _build_small_bundle(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT2",
        )
        b3 = _build_small_bundle(
            tmp_path / "b3",
            release="0.14.2+33333333",
            key=pki["key"],
            cert=pki["cert"],
            boot_tag=b"BOOT3",
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        def _read_rollout(channel: str) -> dict[str, object]:
            env = json.loads((tree / "v1" / "rpi5-arm64" / f"{channel}.json").read_text("utf-8"))
            doc = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))
            rollout: dict[str, object] = doc["rollout"]
            return rollout

        # Publish b1 to stable, pause stable.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--percent",
                    "50",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "pause",
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable")["paused"] is True

        # Publishing another release b2 onto paused stable keeps pause and says so on stderr.
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        err_pub = capsys.readouterr().err.lower()
        assert "paused" in err_pub and "resume" in err_pub
        assert _read_rollout("stable") == {"groups": [], "percent": 0, "paused": True}

        # Publish b3 onto unpaused beta, then promote b3 onto paused stable: keeps pause + stderr.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b3),
                    "--channel",
                    "beta",
                    "--percent",
                    "100",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "promote",
                    "--from",
                    "beta",
                    "--to",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        err_prom = capsys.readouterr().err.lower()
        assert "paused" in err_prom and "resume" in err_prom
        assert _read_rollout("stable") == {"groups": [], "percent": 0, "paused": True}

        # Only `resume` lifts the pause.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "resume",
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        assert _read_rollout("stable")["paused"] is False

    def test_state_command_untrusted_previous_cert_names_transition_keyring(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """up2 R15(b): untrusted prior channel cert error names the transition keyring."""
        import update_channel

        pki_old = _make_ca_and_signer(tmp_path / "pki-old")
        pki_new = _make_ca_and_signer(tmp_path / "pki-new")
        b1 = _build_small_bundle(
            tmp_path / "b1",
            release="0.14.0+11111111",
            key=pki_old["key"],
            cert=pki_old["cert"],
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki_old["key"]),
                    "--cert",
                    str(pki_old["cert"]),
                    "--keyring",
                    str(pki_old["keyring"]),
                ]
            )
            == 0
        )

        # Run a state command with only the new keyring (old cert no longer present).
        capsys.readouterr()
        rc = update_channel.main(
            [
                "--tree",
                str(tree),
                "refresh",
                "--channel",
                "stable",
                "--key",
                str(pki_new["key"]),
                "--cert",
                str(pki_new["cert"]),
                "--keyring",
                str(pki_new["keyring"]),
            ]
        )
        assert rc != 0
        err = capsys.readouterr().err.lower()
        assert "transition keyring" in err

    def test_show_marks_expired_channel(self, tmp_path: Path) -> None:
        """up2 R15(c): show marks a channel whose expires_at has passed."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki", signer_days=730)
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        now = dt.datetime.now(dt.UTC)
        update_channel.publish_bundle(
            tree=tree,
            bundle_path=b1,
            channel="stable",
            days=10,
            key_path=pki["key"],
            cert_path=pki["cert"],
            keyring_path=pki["keyring"],
            now_utc=now,
        )

        # Before expiry: not marked expired.
        live = update_channel.show_tree(tree=tree, keyring_path=pki["keyring"], now_utc=now)
        assert len(live) == 1
        assert live[0].expired is False
        live_line = update_channel._format_show_entry(live[0])
        assert "(expired)" not in live_line.lower()

        # After channel expires_at (while signer cert is still valid): marked expired.
        after_channel_expiry = now + dt.timedelta(days=15)
        expired = update_channel.show_tree(
            tree=tree, keyring_path=pki["keyring"], now_utc=after_channel_expiry
        )
        assert len(expired) == 1
        assert expired[0].expired is True
        exp_line = update_channel._format_show_entry(expired[0])
        assert "(expired)" in exp_line.lower()

    def test_verify_accepts_interrupted_first_publication_with_bundles_and_no_channel(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """up2 R15(d): verify accepts a tree with verified bundles and no channel, and says so."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        # Simulate a first publish interrupted right after the bundle was placed.
        def _abort_after_bundle(step: str) -> None:
            if step == "after_bundle_replace":
                raise RuntimeError("simulated kill before channel write")

        with pytest.raises(RuntimeError, match="simulated kill"):
            update_channel.publish_bundle(
                tree=tree,
                bundle_path=b1,
                channel="stable",
                key_path=pki["key"],
                cert_path=pki["cert"],
                keyring_path=pki["keyring"],
                _step_hook=_abort_after_bundle,
            )

        assert not (tree / "v1" / "rpi5-arm64" / "stable.json").exists()
        bundles = list((tree / "v1" / "rpi5-arm64" / "bundles").glob("*.slot.tar"))
        assert len(bundles) == 1

        # verify accepts the tree and says there are bundles and no channel yet.
        capsys.readouterr()
        rc = update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
        assert rc == 0
        out = capsys.readouterr().out.lower()
        assert "no channel" in out and "bundle" in out

        # A corrupted bundle in a channel-less tree is still refused.
        bundles[0].write_bytes(b"corrupt")
        rc_bad = update_channel.main(
            ["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])]
        )
        assert rc_bad != 0

    def test_signing_cert_warning_silent_when_more_than_180_days_remain(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """up2 R15(e): 180-day warning stays silent for a signer that lives longer."""
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki", signer_days=365)
        b1 = _build_small_bundle(
            tmp_path / "b1", release="0.14.0+11111111", key=pki["key"], cert=pki["cert"]
        )
        tree = tmp_path / "tree"
        tree.mkdir()

        capsys.readouterr()
        rc = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b1),
                "--channel",
                "stable",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        assert rc == 0
        err = capsys.readouterr().err.lower()
        assert "warning:" not in err
        assert "expires in" not in err

    @staticmethod
    def _make_root_img_with_release_manifest(
        work: Path, release_models: list[dict[str, object]]
    ) -> Path:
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

    @classmethod
    def _build_bundle_with_models(
        cls,
        work: Path,
        *,
        release: str,
        key: Path,
        cert: Path,
        release_models: list[dict[str, object]],
    ) -> Path:
        import build_slot_bundle

        work.mkdir(parents=True, exist_ok=True)
        boot_img = work / "boot.img"
        boot_img.write_bytes(b"BOOT-M-" * 512)
        root_img = cls._make_root_img_with_release_manifest(work, release_models)
        bundle_models = [
            {
                "id": m["id"],
                "path": m["path"],
                "sha256": m["sha256"],
                "size_bytes": m["size_bytes"],
            }
            for m in release_models
        ]
        mf_models = work / "bundle-models.json"
        mf_models.write_text(json.dumps(bundle_models), encoding="utf-8")
        out = work / f"silvasonic-{release}.slot.tar"
        build_slot_bundle.build_slot_bundle(
            boot_image=boot_img,
            root_image=root_img,
            release=release,
            platform="rpi5-arm64",
            schema_head=9,
            key_path=key,
            cert_path=cert,
            output_path=out,
            models_path=mf_models,
        )
        return out

    def test_r5_publish_verify_prune_models_and_license_gate(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """up2 R5: publish copies verified models + notices to v1/models/, verifies, and prunes."""
        import hashlib

        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        cache = tmp_path / "model-cache"
        (cache / "birdnet").mkdir(parents=True)
        (cache / "bats").mkdir(parents=True)

        m_bird_bytes = b"BIRDNET-ONNX-WEIGHTS-V1"
        m_bird_sha = hashlib.sha256(m_bird_bytes).hexdigest()
        (cache / "birdnet" / "model.onnx").write_bytes(m_bird_bytes)
        (cache / "birdnet" / "MODEL_LICENSE.txt").write_text(
            "Apache License 2.0\n", encoding="utf-8"
        )

        m_bat_bytes = b"BSG-BAT-ONNX-WEIGHTS-V1"
        m_bat_sha = hashlib.sha256(m_bat_bytes).hexdigest()
        (cache / "bats" / "bat.onnx").write_bytes(m_bat_bytes)
        (cache / "bats" / "LICENSE.txt").write_text("CC BY 4.0 License Text\n", encoding="utf-8")
        (cache / "bats" / "ATTRIBUTION.md").write_text("BSG-BAT Attribution\n", encoding="utf-8")

        rel_models_v1: list[dict[str, object]] = [
            {
                "id": "birdnet-v1",
                "path": "birdnet/model.onnx",
                "source_url": "https://example.invalid/birdnet.onnx",
                "size_bytes": len(m_bird_bytes),
                "sha256": m_bird_sha,
                "license": "Apache-2.0",
            },
            {
                "id": "bats-v1",
                "path": "bats/bat.onnx",
                "source_url": "https://example.invalid/bat.onnx",
                "size_bytes": len(m_bat_bytes),
                "sha256": m_bat_sha,
                "license": "CC-BY-4.0",
            },
        ]
        b1 = self._build_bundle_with_models(
            tmp_path / "b1",
            release="0.14.0+11111111",
            key=pki["key"],
            cert=pki["cert"],
            release_models=rel_models_v1,
        )

        # 1. Non-permissive licence (e.g. CC-BY-NC-4.0) is refused.
        b_nc = self._build_bundle_with_models(
            tmp_path / "b-nc",
            release="0.14.0+nc000001",
            key=pki["key"],
            cert=pki["cert"],
            release_models=[{**rel_models_v1[0], "license": "CC-BY-NC-4.0"}],
        )
        tree = tmp_path / "tree"
        tree.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b_nc),
                    "--model-cache",
                    str(cache),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        err_nc = capsys.readouterr().err
        assert "CC-BY-NC-4.0" in err_nc and "permissive" in err_nc.lower(), err_nc

        # 2. Missing model in --model-cache is refused.
        empty_cache = tmp_path / "empty-cache"
        empty_cache.mkdir()
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--model-cache",
                    str(empty_cache),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            != 0
        )
        err_missing = capsys.readouterr().err
        assert "missing" in err_missing.lower(), err_missing

        # 3. Valid publish places v1/models/<sha256> + licence + CC-BY attribution.
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b1),
                    "--model-cache",
                    str(cache),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        models_dir = tree / "v1" / "models"
        assert (models_dir / m_bird_sha).read_bytes() == m_bird_bytes
        assert (models_dir / f"{m_bird_sha}.license.txt").is_file()
        assert (models_dir / m_bat_sha).read_bytes() == m_bat_bytes
        assert (models_dir / f"{m_bat_sha}.license.txt").is_file()
        assert (models_dir / f"{m_bat_sha}.attribution.txt").is_file()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

        # Removing CC-BY attribution makes verify fail.
        attr_bytes = (models_dir / f"{m_bat_sha}.attribution.txt").read_bytes()
        (models_dir / f"{m_bat_sha}.attribution.txt").unlink()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            != 0
        )
        (models_dir / f"{m_bat_sha}.attribution.txt").write_bytes(attr_bytes)

        # 4. Publish v2 without bat model -> prune removes bat model + sidecars, keeps birdnet.
        b2 = self._build_bundle_with_models(
            tmp_path / "b2",
            release="0.14.1+22222222",
            key=pki["key"],
            cert=pki["cert"],
            release_models=[rel_models_v1[0]],
        )
        assert (
            update_channel.main(
                [
                    "--tree",
                    str(tree),
                    "publish",
                    "--bundle",
                    str(b2),
                    "--model-cache",
                    str(cache),
                    "--channel",
                    "stable",
                    "--key",
                    str(pki["key"]),
                    "--cert",
                    str(pki["cert"]),
                    "--keyring",
                    str(pki["keyring"]),
                ]
            )
            == 0
        )
        pruned = update_channel.prune_tree(tree=tree, yes=True)
        pruned_names = {p.name for p in pruned}
        assert m_bat_sha in pruned_names
        assert f"{m_bat_sha}.license.txt" in pruned_names
        assert f"{m_bat_sha}.attribution.txt" in pruned_names
        assert (models_dir / m_bird_sha).is_file()
        assert not (models_dir / m_bat_sha).exists()
        assert (
            update_channel.main(["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])])
            == 0
        )

    def test_m5_l13_m4_real_model_cache_prune_missing_bundle_and_refusal_reasons(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """M5/L13/M4: publish from model_assets.fetch layout, fail-closed prune, exact errors."""
        import hashlib
        import shutil

        import model_assets
        import update_channel

        pki = _make_ca_and_signer(tmp_path / "pki")
        raw_cache = tmp_path / "raw-dl-cache"
        raw_cache.mkdir()
        bird_bytes = b"BIRDNET-REAL-SHAPE"
        bird_sha = hashlib.sha256(bird_bytes).hexdigest()
        bird_lic_bytes = b"Apache License, Version 2.0\n"
        bird_lic_sha = hashlib.sha256(bird_lic_bytes).hexdigest()
        bat_bytes = b"BSG-BAT-REAL-SHAPE"
        bat_sha = hashlib.sha256(bat_bytes).hexdigest()

        (raw_cache / "BirdNET+_V3.0_Global_12K_FP32.onnx").write_bytes(bird_bytes)
        (raw_cache / "MODEL_LICENSE.txt").write_bytes(bird_lic_bytes)
        (raw_cache / "bsgbat_v0.21_r1.onnx").write_bytes(bat_bytes)

        assets = [
            model_assets.AssetSpec(
                id="birdnet-v3.0-12k-fp32",
                path="birdnet/BirdNET+_V3.0_Global_12K_FP32.onnx",
                source_url="https://example.invalid/BirdNET+_V3.0_Global_12K_FP32.onnx",
                size_bytes=len(bird_bytes),
                sha256=bird_sha,
                license="Apache-2.0",
            ),
            model_assets.AssetSpec(
                id="birdnet-v3.0-license",
                path="birdnet/MODEL_LICENSE.txt",
                source_url="https://example.invalid/MODEL_LICENSE.txt",
                size_bytes=len(bird_lic_bytes),
                sha256=bird_lic_sha,
                license="Apache-2.0",
            ),
            model_assets.AssetSpec(
                id="bats-bsg-bat-0.21-weights",
                path="bats/bsgbat_v0.21_r1.onnx",
                source_url="https://example.invalid/bsgbat_v0.21_r1.onnx",
                size_bytes=len(bat_bytes),
                sha256=bat_sha,
                license="CC-BY-4.0",
            ),
        ]
        # Populate cache strictly via model_assets.fetch_assets (no hand-placed LICENSE.txt!).
        fetched_cache = tmp_path / "fetched-models"
        model_assets.fetch_assets(assets, fetched_cache, cache_dir=raw_cache)

        rel_models = [a.to_dict() for a in assets]
        b_real = self._build_bundle_with_models(
            tmp_path / "b-real",
            release="0.14.0+a1b2c3d4",
            key=pki["key"],
            cert=pki["cert"],
            release_models=rel_models,
        )
        tree = tmp_path / "tree-m5"
        tree.mkdir()

        # M5: publishing real catalogue layout from model_assets.fetch output MUST succeed!
        rc_ok = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b_real),
                "--model-cache",
                str(fetched_cache),
                "--channel",
                "stable",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        out_err = capsys.readouterr()
        assert rc_ok == 0, out_err.err
        models_dir = tree / "v1" / "models"
        assert (models_dir / bat_sha).read_bytes() == bat_bytes
        assert (models_dir / f"{bat_sha}.license.txt").is_file()
        assert (models_dir / f"{bat_sha}.attribution.txt").is_file()

        # M4: corrupted model file (same length) fails verify with exact hash mismatch diagnostic.
        (models_dir / bat_sha).write_bytes(b"X" * len(bat_bytes))
        rc_corrupt = update_channel.main(
            ["--tree", str(tree), "verify", "--keyring", str(pki["keyring"])]
        )
        err_corrupt = capsys.readouterr().err
        assert rc_corrupt != 0
        assert "hash" in err_corrupt.lower() or "sha-256" in err_corrupt.lower(), err_corrupt
        (models_dir / bat_sha).write_bytes(bat_bytes)

        # M4: wrong-hash file in cache refused with explicit message.
        bad_cache = tmp_path / "bad-hash-cache"
        shutil.copytree(fetched_cache, bad_cache)
        (bad_cache / "bats" / "bsgbat_v0.21_r1.onnx").write_bytes(b"Y" * len(bat_bytes))
        rc_bad_hash = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b_real),
                "--model-cache",
                str(bad_cache),
                "--channel",
                "beta",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        err_bad_hash = capsys.readouterr().err
        assert rc_bad_hash != 0
        assert "sha-256" in err_bad_hash.lower() or "hash" in err_bad_hash.lower(), err_bad_hash

        # M4: missing license field in release manifest refused with explicit message.
        no_lic_model = {k: v for k, v in rel_models[0].items() if k != "license"}
        b_nolic = self._build_bundle_with_models(
            tmp_path / "b-nolic",
            release="0.14.0+b1b2c3d4",
            key=pki["key"],
            cert=pki["cert"],
            release_models=[no_lic_model],
        )
        rc_nolic = update_channel.main(
            [
                "--tree",
                str(tree),
                "publish",
                "--bundle",
                str(b_nolic),
                "--model-cache",
                str(fetched_cache),
                "--channel",
                "beta",
                "--key",
                str(pki["key"]),
                "--cert",
                str(pki["cert"]),
                "--keyring",
                str(pki["keyring"]),
            ]
        )
        err_nolic = capsys.readouterr().err
        assert rc_nolic != 0
        assert "licen" in err_nolic.lower(), err_nolic

        # L13: prune --yes MUST fail closed (leaving v1/models intact) when a live channel's
        #      bundle file is absent locally (channel-only workstation).
        for bundle_f in (tree / "v1" / "rpi5-arm64" / "bundles").glob("*.slot.tar"):
            bundle_f.unlink()
        with pytest.raises(update_channel.UpdateChannelError, match="missing"):
            update_channel.prune_tree(tree=tree, yes=True)
        assert (models_dir / bat_sha).read_bytes() == bat_bytes
        assert (models_dir / bird_sha).read_bytes() == bird_bytes
