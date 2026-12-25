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

        # L1 (B3): a registered arbitrary secret (e.g. Wi-Fi PSK with no pattern) must be refused.
        from _provision.secrets import SecretRedactor

        redactor = SecretRedactor()
        registered_psk = "PlaintextWifiKeyWithNoPattern987"
        redactor.register(registered_psk)
        bad_registered = _sample_event(name=f"Site {registered_psk}")
        with pytest.raises(SecretLeakError):
            ledger.append_event(lp, bad_registered, redactor=redactor)

        assert not lp.exists() or lp.read_text(encoding="utf-8") == ""

    def test_ledger_accepts_real_fleet_token_prefixes_with_dash_and_underscore(
        self, tmp_path: Path
    ) -> None:
        """F1: fleet server prefixes use urlsafe base64 alphabet including '-' and '_'."""
        from _provision import ledger
        from silvasonic.fleet import tokens as fleet_tokens

        lp = tmp_path / "prefixes.ledger.jsonl"
        for idx, prefix in enumerate(("sft_Ab3d", "sft_a-b3", "sft_a_b3", "sft_-_-_", "sft_9-0_")):
            ev = _sample_event(
                event="written",
                name=f"Fixed-{idx}",
                host=f"silvasonic-fixed-{idx}",
                token_prefix=prefix,
            )
            ledger.append_event(lp, ev)

        # Also check 200 real generated prefixes from services/fleet's token generator.
        for idx in range(200):
            prefix = fleet_tokens.prefix_of(fleet_tokens.new_secret())
            ev = _sample_event(
                event="written",
                name=f"Gen-{idx}",
                host=f"silvasonic-gen-{idx}",
                token_prefix=prefix,
            )
            ledger.append_event(lp, ev)

        assert len(ledger.read_ledger(lp)) == 205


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

    def test_complete_last_line_with_unknown_event_raises_corruption_not_torn(
        self, tmp_path: Path
    ) -> None:
        """L7: a complete JSON last line with an unknown event is schema corruption, not torn."""
        from _provision import ledger

        lp = tmp_path / "future.ledger.jsonl"
        ev1 = _sample_event(event="written", name="Alpha", host="silvasonic-alpha")
        ledger.append_event(lp, ev1)
        valid_bytes = lp.read_bytes()
        # Append a syntactically valid, newline-terminated JSON line with an unknown event kind.
        lp.write_bytes(valid_bytes + valid_bytes.replace(b'"written"', b'"archived"'))

        with pytest.raises(ledger.LedgerCorruptionError) as exc_info:
            ledger.read_ledger(lp)
        assert not isinstance(exc_info.value, ledger.TornLedgerError)
        assert exc_info.value.line_number == 2

    def test_check_cli_reports_torn_ledger_done_station_and_foreign_batch_id(
        self, tmp_path: Path
    ) -> None:
        """L7: same-batch written station passes as done; foreign batch.id and torn tail fail."""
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

[[stations]]
name = "Brook West"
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

        # 1. Written station under the same batch.id passes and is reported as done (L7).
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
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc1.returncode == 0, proc1.stderr
        doc = json.loads(proc1.stdout)
        assert doc["ok"] is True
        assert doc["done_count"] == 1
        assert doc["done_stations"] == ["Meadow North"]
        assert {s["name"]: s["status"] for s in doc["stations"]} == {
            "Meadow North": "done",
            "Brook West": "pending",
        }

        # Human output also passes and reports done count.
        proc1_text = subprocess.run(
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
        assert proc1_text.returncode == 0, proc1_text.stderr
        assert "1 done" in proc1_text.stdout

        # 2. A ledger belonging to another batch.id is refused (L7).
        other_batch = tmp_path / "other.toml"
        other_batch.write_text(
            f"""
[batch]
id = "autumn-2027"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"

[[stations]]
name = "Meadow North"
gateway_login = "bench-gw"
""",
            encoding="utf-8",
        )
        other_lp = ledger.ledger_path_for_batch(other_batch)
        ledger.append_event(other_lp, ev)  # batch_id="spring-2027" != "autumn-2027"
        proc_foreign = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(other_batch),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_foreign.returncode != 0
        assert "batch" in (proc_foreign.stdout + proc_foreign.stderr).lower()

        # 3. Torn last line in ledger is reported by check.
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

        # Explicit retry of an interrupted run reuses its station_id (same PID or dead PID).
        retried = ledger.claim_station_for_retry_or_replace(
            lp,
            batch_id="spring-2027",
            name="Meadow North",
            host="silvasonic-meadow-north",
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
            retry_interrupted=True,
        )
        assert retried.station_id == first.station_id
        assert retried.event == "started"
        assert len(ledger.read_ledger(lp)) == 2

    def test_named_claim_enforces_exclusivity_replace_flag_and_host_ownership(
        self, tmp_path: Path
    ) -> None:
        """F2: concurrent named claims have 1 winner; written needs replace=True; hosts unique."""
        from _provision import ledger

        lp = tmp_path / "named_race.ledger.jsonl"

        # 1. Four concurrent OS processes racing on the same new station name: exactly 1 winner.
        ready_dir = tmp_path / "ready_named"
        ready_dir.mkdir()
        go_file = tmp_path / "go_named"
        worker_code = f"""
import json, sys, time
from pathlib import Path

sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

lp = Path({str(lp)!r})
wid = sys.argv[1]
Path({str(ready_dir)!r}, wid).write_text("ready")
while not Path({str(go_file)!r}).exists():
    time.sleep(0.005)
try:
    ev = ledger.claim_station_for_retry_or_replace(
        lp,
        batch_id="race-named",
        name="Single Station",
        host="silvasonic-single",
        bundle_release="0.14.0+12345678",
        bundle_sha256="c" * 64,
    )
    print(json.dumps({{"ok": True, "station_id": ev.station_id}}))
except ledger.LedgerError as exc:
    print(json.dumps({{"ok": False, "error": str(exc)}}))
"""
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, f"w{i}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(4)
        ]
        import time

        deadline = time.monotonic() + 10.0
        while len(list(ready_dir.iterdir())) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        go_file.write_text("go")

        winners = []
        for proc in procs:
            out, err = proc.communicate(timeout=30.0)
            assert proc.returncode == 0, err
            res = json.loads(out)
            if res["ok"]:
                winners.append(res["station_id"])
        assert len(winners) == 1
        station_id = winners[0]
        assert len(ledger.read_ledger(lp)) == 1

        # 2. A station whose latest event is 'started' is refused without retry_interrupted=True.
        with pytest.raises(ledger.LedgerError, match=r"started|in progress"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="race-named",
                name="Single Station",
                host="silvasonic-single",
                bundle_release="0.14.0+12345678",
                bundle_sha256="c" * 64,
            )

        # 3. A live sibling process holding an active started claim blocks even retry_interrupted.
        live_lp = tmp_path / "live_claim.ledger.jsonl"
        live_started = tmp_path / "live_started"
        live_stop = tmp_path / "live_stop"
        holder_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger
ev = ledger.claim_next_station(
    Path({str(live_lp)!r}),
    batch_id="live-b",
    candidates=[("LiveOne", "silvasonic-liveone")],
    bundle_release="0.14.0+12345678",
    bundle_sha256="c" * 64,
)
assert ev is not None
Path({str(live_started)!r}).write_text(ev.station_id)
while not Path({str(live_stop)!r}).exists():
    time.sleep(0.02)
"""
        holder = subprocess.Popen([sys.executable, "-c", holder_code])
        try:
            deadline = time.monotonic() + 10.0
            while not live_started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert live_started.exists()
            with pytest.raises(ledger.LedgerError, match=r"active|live"):
                ledger.claim_station_for_retry_or_replace(
                    live_lp,
                    batch_id="live-b",
                    name="LiveOne",
                    host="silvasonic-liveone",
                    bundle_release="0.14.0+12345678",
                    bundle_sha256="c" * 64,
                    retry_interrupted=True,
                )
        finally:
            live_stop.write_text("stop")
            holder.wait(timeout=10.0)

        # Once the holder process exits without writing 'written', explicit retry succeeds.
        resumed = ledger.claim_station_for_retry_or_replace(
            live_lp,
            batch_id="live-b",
            name="LiveOne",
            host="silvasonic-liveone",
            bundle_release="0.14.0+12345678",
            bundle_sha256="c" * 64,
            retry_interrupted=True,
        )
        assert resumed.station_id == live_started.read_text(encoding="utf-8").strip()

        # 4. After 'written', claim without replace=True is refused; with replace=True, 1 of 4 wins.
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="written",
                batch_id="race-named",
                station_id=station_id,
                name="Single Station",
                host="silvasonic-single",
            ),
        )
        with pytest.raises(ledger.LedgerError, match="replace"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="race-named",
                name="Single Station",
                host="silvasonic-single",
                bundle_release="0.14.0+12345678",
                bundle_sha256="c" * 64,
            )

        # 5. Unknown station name using a host owned by another station is refused.
        with pytest.raises(ledger.LedgerError, match="host"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="race-named",
                name="Other Station",
                host="silvasonic-single",
                bundle_release="0.14.0+12345678",
                bundle_sha256="c" * 64,
            )

        # 6. Four processes racing with replace=True on the written station: exactly 1 winner.
        ready_rep = tmp_path / "ready_rep"
        ready_rep.mkdir()
        go_rep = tmp_path / "go_rep"
        rep_code = f"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger
Path({str(ready_rep)!r}, sys.argv[1]).write_text("ready")
while not Path({str(go_rep)!r}).exists():
    time.sleep(0.005)
try:
    ev = ledger.claim_station_for_retry_or_replace(
        Path({str(lp)!r}),
        batch_id="race-named",
        name="Single Station",
        host="silvasonic-single",
        bundle_release="0.14.0+12345678",
        bundle_sha256="c" * 64,
        replace=True,
    )
    print(json.dumps({{"ok": True, "station_id": ev.station_id}}))
except ledger.LedgerError as exc:
    print(json.dumps({{"ok": False, "error": str(exc)}}))
"""
        rep_procs = [
            subprocess.Popen(
                [sys.executable, "-c", rep_code, f"r{i}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(4)
        ]
        deadline = time.monotonic() + 10.0
        while len(list(ready_rep.iterdir())) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        go_rep.write_text("go")
        rep_winners = []
        for proc in rep_procs:
            out, err = proc.communicate(timeout=30.0)
            assert proc.returncode == 0, err
            res = json.loads(out)
            if res["ok"]:
                rep_winners.append(res["station_id"])
        assert rep_winners == [station_id]

    def test_replaced_station_requires_replace_flag_and_retired_is_always_refused(
        self, tmp_path: Path
    ) -> None:
        """M1 & L1 (B22): 'replaced' needs replace=True; 'retired' is refused even with replace."""
        from _provision import ledger

        lp = tmp_path / "lifecycle.ledger.jsonl"
        sid = str(uuid.uuid4())
        for kind in ("started", "written", "replaced"):
            ledger.append_event(
                lp, _sample_event(event=kind, station_id=sid, name="One", host="h-one")
            )

        # M1: plain claim after 'replaced' must be refused without replace=True.
        with pytest.raises(ledger.LedgerError, match="replace"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="spring-2027",
                name="One",
                host="h-one",
                bundle_release="0.14.0+12345678",
                bundle_sha256="a" * 64,
            )

        # Explicit replace=True after 'replaced' succeeds and keeps station_id.
        ev_rep = ledger.claim_station_for_retry_or_replace(
            lp,
            batch_id="spring-2027",
            name="One",
            host="h-one",
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
            replace=True,
        )
        assert ev_rep.station_id == sid

        # L1 (B22): 'retired' is refused even with replace=True or retry_interrupted=True.
        ledger.append_event(
            lp, _sample_event(event="retired", station_id=sid, name="One", host="h-one")
        )
        with pytest.raises(ledger.LedgerError, match="retired"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="spring-2027",
                name="One",
                host="h-one",
                bundle_release="0.14.0+12345678",
                bundle_sha256="a" * 64,
                replace=True,
            )

    def test_claim_next_station_skips_host_already_in_ledger_under_other_name(
        self, tmp_path: Path
    ) -> None:
        """L1 (B21): claim_next_station skips candidates whose host is already taken."""
        from _provision import ledger

        lp = tmp_path / "host_skip.ledger.jsonl"
        ledger.append_event(
            lp, _sample_event(event="written", name="OldStation", host="silvasonic-shared")
        )
        claimed = ledger.claim_next_station(
            lp,
            batch_id="spring-2027",
            candidates=[
                ("NewStationSameHost", "silvasonic-shared"),
                ("FreshStation", "silvasonic-fresh"),
            ],
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
        )
        assert claimed is not None
        assert claimed.name == "FreshStation"
        assert claimed.host == "silvasonic-fresh"

    def test_corrupt_claims_file_fails_closed_on_retry(self, tmp_path: Path) -> None:
        """L7: a damaged .claims.json must fail closed instead of dropping active claims."""
        from _provision import ledger

        lp = tmp_path / "corrupt_claims.ledger.jsonl"
        first = ledger.claim_next_station(
            lp,
            batch_id="spring-2027",
            candidates=[("One", "silvasonic-one")],
            bundle_release="0.14.0+12345678",
            bundle_sha256="a" * 64,
        )
        assert first is not None
        claims_file = tmp_path / ".corrupt_claims.ledger.jsonl.claims.json"
        claims_file.write_text("{damaged json", encoding="utf-8")

        with pytest.raises(ledger.LedgerError, match="claims"):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="spring-2027",
                name="One",
                host="silvasonic-one",
                bundle_release="0.14.0+12345678",
                bundle_sha256="a" * 64,
                retry_interrupted=True,
            )

    def test_l1_failed_claim_leaves_no_started_line(self, tmp_path: Path) -> None:
        """R0/L1: damaged claims file fails BEFORE appending any started line."""
        from _provision import ledger

        lp = tmp_path / "l1_next.ledger.jsonl"
        ledger._claims_path_for_ledger(lp).write_text("{damaged", encoding="utf-8")
        cands = [("One", "h-one"), ("Two", "h-two"), ("Three", "h-three")]
        for _ in range(3):
            with pytest.raises(ledger.LedgerError):
                ledger.claim_next_station(
                    lp,
                    batch_id="b",
                    candidates=cands,
                    bundle_release="r",
                    bundle_sha256="0" * 64,
                )
        assert not lp.exists() or ledger.read_ledger(lp) == []

        # Named claim must also leave no started line when claims file is damaged.
        lp2 = tmp_path / "l1_named.ledger.jsonl"
        ledger._claims_path_for_ledger(lp2).write_text("{damaged", encoding="utf-8")
        with pytest.raises(ledger.LedgerError):
            ledger.claim_station_for_retry_or_replace(
                lp2,
                batch_id="b",
                name="One",
                host="h-one",
                bundle_release="r",
                bundle_sha256="0" * 64,
            )
        assert not lp2.exists() or ledger.read_ledger(lp2) == []

    @pytest.mark.parametrize("entry", ["garbage", {"pid": "not-an-int"}, {"starttime": "1"}])
    def test_l2_malformed_claim_entry_is_refused(self, tmp_path: Path, entry: object) -> None:
        """R0/L2: any malformed entry in .claims.json is refused."""
        from _provision import ledger

        lp = tmp_path / "l2.ledger.jsonl"
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="started",
                batch_id="b",
                station_id=str(uuid.uuid4()),
                name="One",
                host="h-one",
            ),
        )
        ledger._claims_path_for_ledger(lp).write_text(json.dumps({"One": entry}), encoding="utf-8")
        with pytest.raises(ledger.LedgerError):
            ledger.claim_station_for_retry_or_replace(
                lp,
                batch_id="b",
                name="One",
                host="h-one",
                bundle_release="r",
                bundle_sha256="0" * 64,
                retry_interrupted=True,
            )

    def test_l8_redactor_error_in_ledger_names_cause(self, tmp_path: Path) -> None:
        """R0/L8: a registered secret substring match names both the field and the cause."""
        from _provision import ledger
        from _provision.secrets import SecretLeakError, SecretRedactor

        lp = tmp_path / "l8_cause.ledger.jsonl"
        redactor = SecretRedactor()
        redactor.register("silvasonic")
        ev = _sample_event(event="started", name="One", host="silvasonic-one")
        with pytest.raises(SecretLeakError) as exc_info:
            ledger.append_event(lp, ev, redactor=redactor)
        msg = str(exc_info.value).lower()
        assert "host" in msg
        assert "substring" in msg or "registered secret" in msg
        assert "cause" in msg or "overlap" in msg or "matches" in msg

    def test_r6_every_interrupted_medium_is_named_in_reservation(self, tmp_path: Path) -> None:
        """R6 (L3): reservation names every distinct non-refused interrupted medium serial."""
        from _provision import ledger

        lp = tmp_path / "r6_multi.ledger.jsonl"
        sid = ledger.generate_uuid7()
        for serial in ("CARD-A", "CARD-B", "CARD-A"):
            ledger.record_write_started(
                lp,
                batch_id="b",
                station_id=sid,
                name="S",
                host="s",
                bundle_release="1",
                bundle_sha256="0" * 64,
                medium=ledger.MediumRecord(serial=serial),
            )
        refused_ev = ledger.record_write_started(
            lp,
            batch_id="b",
            station_id=sid,
            name="S",
            host="s",
            bundle_release="1",
            bundle_sha256="0" * 64,
            medium=ledger.MediumRecord(serial="CARD-REFUSED"),
        )
        ledger.mark_started_refused(lp, "S", refused_ev.timestamp, attempt_id=refused_ev.attempt_id)

        r_auto = ledger.reserve_station_for_write(lp, batch_id="b", candidates=[("S", "s")])
        assert r_auto is not None
        assert "CARD-A" in str(r_auto) and "CARD-B" in str(r_auto), r_auto
        assert "CARD-REFUSED" not in str(r_auto), r_auto
        assert r_auto.prior_medium_serials == ("CARD-A", "CARD-B")

        r_named = ledger.reserve_station_for_write(
            lp, batch_id="b", candidates=[("S", "s")], station_name="S"
        )
        assert r_named is not None
        assert r_named.prior_medium_serials == ("CARD-A", "CARD-B")
