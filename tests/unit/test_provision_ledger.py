"""Unit tests for the append-only provisioning ledger (ADR-0057 §2.3, §2.4, R3)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import (
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
PROVISION_SCRIPT = PROVISION_DIR / "provision.py"

if str(PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(PROVISION_DIR))


def _sample_event(
    *,
    event: Any = "started",
    batch_id: str = "spring-2027",
    station_id: str | None = None,
    name: str = "Meadow North",
    host: str = "silvasonic-meadow-north",
    token_id: str | None = None,
    token_prefix: str | None = None,
) -> Any:
    from _provision import ledger

    return ledger.LedgerEvent(
        event=event,
        batch_id=batch_id,
        station_id=station_id or str(uuid.uuid4()),
        name=name,
        host=host,
        bundle_release="0.14.0+12345678",
        bundle_sha256="a" * 64,
        medium=ledger.MediumRecord(
            model="SDXC Test Card",
            size_bytes=64 * 1000**3,
            serial="CARD-0001",
            gpt_guid=str(uuid.uuid4()),
        ),
        token_id=token_id or str(uuid.uuid4()),
        token_prefix=token_prefix or "sft_9c1e",
        ssh_host_key_fingerprints={
            "ed25519": "SHA256:ed25519fingerprint",
            "ecdsa": "SHA256:ecdsafingerprint",
            "rsa": "SHA256:rsafingerprint",
        },
        timestamp="2026-12-24T20:00:00Z",
    )


class TestLedgerAppendAndDurability:
    """Append-only one-line-per-event semantics, fsync, and secret refusal."""

    def test_append_writes_one_jsonl_line_with_fsync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import ledger

        lp = ledger.ledger_path_for_batch(tmp_path / "spring-2027.toml")
        assert lp == tmp_path / "spring-2027.ledger.jsonl"

        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def _spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", _spy_fsync)

        ev1 = _sample_event(event="started", name="Alpha", host="silvasonic-alpha")
        ev2 = _sample_event(
            event="written",
            station_id=ev1.station_id,
            name="Alpha",
            host="silvasonic-alpha",
        )
        ledger.append_event(lp, ev1)
        assert len(fsync_calls) >= 1
        before_second = len(fsync_calls)
        ledger.append_event(lp, ev2)
        assert len(fsync_calls) > before_second

        raw_lines = lp.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 2
        parsed = ledger.read_ledger(lp)
        assert len(parsed) == 2
        assert parsed[0].event == "started"
        assert parsed[1].event == "written"
        assert parsed[0].station_id == parsed[1].station_id

    def test_ledger_refuses_secrets_in_events(self, tmp_path: Path) -> None:
        from _provision import ledger
        from _provision.secrets import SecretLeakError

        lp = tmp_path / "batch.ledger.jsonl"

        # Full fleet token in token_prefix must be refused.
        bad_tok = _sample_event(token_prefix="sft_FULL_SECRET_TOKEN_VALUE_123456")
        with pytest.raises(SecretLeakError):
            ledger.append_event(lp, bad_tok)

        # Bcrypt hash smuggled into any string field must be refused.
        bad_hash = _sample_event(name=f"Station {TEST_BCRYPT_HASH}")
        with pytest.raises(SecretLeakError):
            ledger.append_event(lp, bad_hash)

        assert not lp.exists() or lp.read_text(encoding="utf-8") == ""


class TestLedgerTornLastLine:
    """A torn last line is recognized and reported, never silently dropped."""

    @pytest.mark.parametrize(
        "torn_tail",
        [
            b'{"schema_version":1,"event":"started","name":"Half',  # truncated JSON, no LF
            b'{"schema_version":1,"event":"started","name":"Half"\n',  # truncated JSON with LF
            b'{"schema_version":1,"event":"started"}\xff\xfe',  # invalid UTF-8 tail
        ],
    )
    def test_torn_last_line_recognized_on_read_append_and_claim(
        self, tmp_path: Path, torn_tail: bytes
    ) -> None:
        from _provision import ledger

        lp = tmp_path / "torn.ledger.jsonl"
        ev1 = _sample_event(event="written", name="Alpha", host="silvasonic-alpha")
        ledger.append_event(lp, ev1)
        valid_bytes = lp.read_bytes()
        lp.write_bytes(valid_bytes + torn_tail)

        with pytest.raises(ledger.TornLedgerError) as exc_read:
            ledger.read_ledger(lp)
        assert exc_read.value.line_number == 2

        ev2 = _sample_event(event="started", name="Beta", host="silvasonic-beta")
        with pytest.raises(ledger.TornLedgerError) as exc_append:
            ledger.append_event(lp, ev2)
        assert exc_append.value.line_number == 2

        with pytest.raises(ledger.TornLedgerError) as exc_claim:
            ledger.claim_next_station(
                lp,
                batch_id="spring-2027",
                candidates=[("Beta", "silvasonic-beta")],
                bundle_release="0.14.0+12345678",
                bundle_sha256="a" * 64,
            )
        assert exc_claim.value.line_number == 2

        # File bytes were not silently truncated or overwritten.
        assert lp.read_bytes() == valid_bytes + torn_tail

    def test_check_cli_reports_torn_ledger_and_already_written_station(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger

        built = build_test_slot_bundle(tmp_path / "b")
        cache_dir = tmp_path / "cache"
        models_dir = cache_dir / "models"
        for rel_path, blob in built.model_blobs.items():
            dst = models_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        batch_file = tmp_path / "spring.toml"
        batch_file.write_text(
            f"""
[batch]
id = "spring-2027"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"

[[stations]]
name = "Meadow North"
gateway_login = "bench-gw"
""",
            encoding="utf-8",
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        ev = _sample_event(
            event="written",
            batch_id="spring-2027",
            name="Meadow North",
            host="silvasonic-meadow-north",
        )
        ledger.append_event(lp, ev)

        # 1. Written station is refused by check.
        proc1 = subprocess.run(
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
        assert proc1.returncode != 0
        assert "already_written" in (proc1.stdout + proc1.stderr)

        # 2. Torn last line in ledger is reported by check.
        lp.write_bytes(lp.read_bytes() + b'{"event":"started","name":"CutOff')
        proc2 = subprocess.run(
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
        assert proc2.returncode != 0
        assert "torn" in (proc2.stdout + proc2.stderr).lower()


class TestLedgerConcurrentClaim:
    """Two (or more) concurrent OS processes never claim the same station."""

    def test_four_processes_never_claim_the_same_station(self, tmp_path: Path) -> None:
        from _provision import ledger

        lp = tmp_path / "concurrent.ledger.jsonl"
        station_count = 16
        candidates = [
            (f"Station-{i:02d}", f"silvasonic-station-{i:02d}") for i in range(station_count)
        ]
        candidates_json = json.dumps(candidates)
        ready_dir = tmp_path / "ready"
        ready_dir.mkdir()
        go_file = tmp_path / "go"

        worker_code = f"""
import json, sys, time
from pathlib import Path

sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

lp = Path({str(lp)!r})
candidates = [tuple(x) for x in json.loads({candidates_json!r})]
worker_id = sys.argv[1]
Path({str(ready_dir)!r}, worker_id).write_text("ready")
while not Path({str(go_file)!r}).exists():
    time.sleep(0.005)

claimed = []
while True:
    ev = ledger.claim_next_station(
        lp,
        batch_id="race-batch",
        candidates=candidates,
        bundle_release="0.14.0+12345678",
        bundle_sha256="b" * 64,
    )
    if ev is None:
        break
    claimed.append(ev.name)
print(json.dumps(claimed))
"""

        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, f"w{idx}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for idx in range(4)
        ]
        # Wait until all 4 workers are initialized, then release them simultaneously.
        import time

        deadline = time.monotonic() + 10.0
        while len(list(ready_dir.iterdir())) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        go_file.write_text("go")

        all_claimed: list[str] = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=30.0)
            assert proc.returncode == 0, stderr
            worker_claimed = json.loads(stdout)
            all_claimed.extend(worker_claimed)

        # Every station claimed exactly once; zero duplicates across all processes.
        assert len(all_claimed) == station_count
        assert len(set(all_claimed)) == station_count
        assert set(all_claimed) == {name for name, _ in candidates}

        # Every line in the ledger is valid JSON and matches the claims.
        events = ledger.read_ledger(lp)
        assert len(events) == station_count
        assert {ev.name for ev in events} == {name for name, _ in candidates}
        assert len({ev.station_id for ev in events}) == station_count

    def test_replace_or_retry_reuses_station_id_from_ledger(self, tmp_path: Path) -> None:
        from _provision import ledger

        lp = tmp_path / "replace.ledger.jsonl"
        first = ledger.claim_next_station(
            lp,
            batch_id="spring-2027",
            candidates=[("Meadow North", "silvasonic-meadow-north")],
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
        )
        assert first is not None
        # Second normal claim finds no remaining station.
        second = ledger.claim_next_station(
            lp,
            batch_id="spring-2027",
            candidates=[("Meadow North", "silvasonic-meadow-north")],
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
        )
        assert second is None

        # Explicit retry / replace of the same station reuses its station_id.
        retried = ledger.claim_station_for_retry_or_replace(
            lp,
            batch_id="spring-2027",
            name="Meadow North",
            host="silvasonic-meadow-north",
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
        )
        assert retried.station_id == first.station_id
        assert retried.event == "started"
        assert len(ledger.read_ledger(lp)) == 2
