"""Red-first unit tests reproducing every code finding from ``.workpack/mass1/review_2.md``.

Covers:
- M-A: A card inserted while the confirmation prompt stands is NOT taken, and a failed
  baseline ``lsblk`` snapshot retries and fails closed instead of silently freeing cards.
- M-B: A model write whose ``debugfs -w`` emits an error (while exiting 0) or whose
  content on the medium does not match size + SHA-256 on uncached read-back is refused.
- M-C: A hanging disk inspection is terminated promptly by two Ctrl-Cs or the series
  deadline, and runs in its reader's worker thread without blocking sibling readers.
- L-A: An unusable ``--labels`` path fails before confirmation, and a path that becomes
  unwritable mid-run still emits the end summary before reporting the labels error.
- L-B: ``sudo`` stderr checks run under ``LC_ALL=C`` (without ``LANGUAGE``) so a
  localized workstation (e.g. ``de_DE.UTF-8``) still triggers ``SudoAuthRequiredError``.
- L-C: Reaching ``max_wait_s`` emits a ``deadline`` event and returns a non-zero exit
  code when stations/boards remain unwritten.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_ROOT = REPO_ROOT / "deploy" / "provision"
if str(PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVISION_ROOT))

from tests.unit._provision_fixtures import (  # noqa: E402
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_disk as _disk_for_reader,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_sparse,
    _read_head,
    _setup_batch,
)
from tests.unit.test_provision_mass_review1 import _is_lock_held  # noqa: E402


@pytest.mark.unit
class TestMassReview2Findings:
    """Red-first reproduction suite for M-A, M-B, M-C, L-A, L-B, and L-C."""

    def test_ma_card_inserted_during_prompt_is_not_taken_and_failed_baseline_fails_closed(
        self, tmp_path: Path
    ) -> None:
        """M-A: card inserted during prompt is not taken; failed baseline lsblk fails closed."""
        from _provision import disks, series, writer_child

        # Sub-case 1: card inserted while the confirmation prompt is waiting for "y".
        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path / "case1", station_names=("Prompt Guard",)
        )
        card_during = _make_sparse(tmp_path / "case1" / "during.raw")
        head_before = _read_head(card_during, 512)
        d_during = _disk_for_reader(
            card_during, name="sdb", serial="MA-DURING", by_path="pci-ma-lun0"
        )

        lock = threading.Lock()
        active_disks: list[Any] = []
        now = {"t": 0.0}

        def _facts1() -> list[Any]:
            with lock:
                return list(active_disks)

        def _confirm_insert_during(_prompt: str) -> str:
            # Operator inserts a blank card BEFORE answering "y"!
            with lock:
                active_disks.append(d_during)
            return "y"

        def _child1(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts1,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res1 = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts1,
            confirm_fn=_confirm_insert_during,
            child_runner=_child1,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (time.sleep(0.02), now.__setitem__("t", now["t"] + 0.25))[1],
            install_sigint_handler=False,
            stop_after_idle_polls=3,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res1.written == (), (
            "card inserted while confirmation prompt stood was wrongly written"
        )
        assert _read_head(card_during, 512) == head_before
        assert any(r.reader_id == "pci-ma-lun0" for r in res1.rejected)

        # Sub-case 2: lsblk fails at the baseline snapshot -> must retry / fail closed,
        # never proceed with an empty baseline and overwrite pre-existing cards!
        built2, cache2, mcache2, batch2, helper2 = _setup_batch(
            tmp_path / "case2", station_names=("Fail Closed",)
        )
        card_pre = _make_sparse(tmp_path / "case2" / "pre.raw")
        pre_head = _read_head(card_pre, 512)
        d_pre = _disk_for_reader(card_pre, name="sdc", serial="MA-PRE", by_path="pci-ma-lun1")
        calls = {"n": 0}
        now2 = {"t": 0.0}

        def _facts_fail_once() -> list[Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise disks.DiskError("transient lsblk failure at baseline")
            return [d_pre]

        res2 = series.write_many(
            batch2,
            source="readers",
            parallel=1,
            keyring_path=built2.keyring_path,
            cache_dir=cache2,
            model_cache=mcache2,
            secret_command=[str(helper2)],
            facts_reader=_facts_fail_once,
            confirm_fn=lambda _p: "y",
            child_runner=_child1,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now2["t"],
            sleep_fn=lambda _dt: (time.sleep(0.02), now2.__setitem__("t", now2["t"] + 0.25))[1],
            install_sigint_handler=False,
            stop_after_idle_polls=3,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.written == (), "failed baseline lsblk freed pre-existing card and wrote it"
        assert _read_head(card_pre, 512) == pre_head

        # Sub-case 3: persistent lsblk failure at baseline raises SeriesError (never silent).
        with pytest.raises(series.SeriesError):
            series.write_many(
                batch2,
                source="readers",
                parallel=1,
                keyring_path=built2.keyring_path,
                cache_dir=cache2,
                model_cache=mcache2,
                secret_command=[str(helper2)],
                facts_reader=lambda: (_ for _ in ()).throw(disks.DiskError("lsblk broken")),
                confirm_fn=lambda _p: "y",
                child_runner=_child1,
                output_stream=io.StringIO(),
                is_tty=False,
                poll_interval_s=0.0,
                sleep_fn=lambda _dt: None,
                install_sigint_handler=False,
                max_polls=50,
                _allow_sparse_file_for_tests=True,
            )

    def test_mb_model_write_error_and_truncated_model_on_medium_are_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M-B: debugfs -w stderr error and medium model read-back mismatch must fail write."""
        from _provision import batch, bundle_cache, ledger, secrets, staging, writer_child

        model_blob = b"BIRDNET-MODEL-PAYLOAD-" * 4096
        built = build_test_slot_bundle(
            tmp_path / "bundle_src",
            model_blobs={"birdnet/model.bin": model_blob},
            include_rpi_eeprom=True,
        )
        model_cache = tmp_path / "model_cache"
        model_cache.mkdir()
        for rel, blob in built.model_blobs.items():
            dst = model_cache / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "mb-batch"\nbundle = "{built.bundle_path}"\n'
            f'bundle_sha256 = "{built.bundle_sha256}"\n'
            'group = "north"\nupdate_channel = "stable"\n\n'
            "[defaults]\nlatitude = 54.0\nlongitude = 10.0\n"
            'timezone = "Europe/Berlin"\nmicrophone_profile = "generic_usb"\n'
            'microphones_expected = 1\ngateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Model Integrity"\n',
            encoding="utf-8",
        )
        spec, _ = batch.parse_and_validate_batch(batch_file)
        assert spec is not None
        prepared = bundle_cache.prepare_bundle_and_models(
            spec.bundle_path,
            expected_sha256=spec.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=tmp_path / "cache",
            model_source_cache=model_cache,
        )
        gw = secrets.GatewayLoginSecret(user="operator", password_hash=TEST_BCRYPT_HASH)

        def _make_plan(
            img: Path, staged: staging.StagedStation
        ) -> tuple[Any, writer_child.WritePlan]:
            d = _disk_for_reader(img, name="sdb", serial="MB-1", by_path="pci-mb-lun0")
            plan = writer_child.WritePlan(
                device_path=d.path,
                expected_real_path=d.real_path,
                expected_model=d.model,
                expected_serial=d.serial,
                expected_size_bytes=d.size_bytes,
                expected_st_rdev=d.st_rdev,
                expected_st_ino=d.st_ino,
                boot_img_path=str(prepared.boot_img_path),
                boot_sha256=prepared.bundle_manifest.boot_sha256,
                boot_size_bytes=prepared.bundle_manifest.boot_size_bytes,
                root_img_path=str(prepared.root_img_path),
                root_sha256=prepared.bundle_manifest.root_sha256,
                root_size_bytes=prepared.bundle_manifest.root_size_bytes,
                bootsel_dir=str(staged.bootsel_dir),
                data_dir=str(staged.data_dir),
                data_manifest=tuple(
                    writer_child.PlanManifestEntry(
                        rel_path=e.rel_path,
                        kind=e.kind,
                        uid=e.uid,
                        gid=e.gid,
                        mode=e.mode,
                    )
                    for e in staged.manifest.entries
                ),
                model_files=tuple(
                    writer_child.PlanModelFile(
                        rel_path=m.rel_path,
                        src_path=str(m.src_path),
                        sha256=m.sha256,
                        size_bytes=m.size_bytes,
                    )
                    for m in staged.model_files
                ),
                readback_files=("identity/station-id",),
            )
            return d, plan

        # Sub-case 1: debugfs -w exits 0 but prints an allocation error on stderr!
        img1 = _make_sparse(tmp_path / "disk1.raw")
        real_run_debugfs = writer_child._run_debugfs_script

        def _failing_write_debugfs(
            ext4_target: str, commands: Any, *, write: bool, work_dir: Path, redactor: Any = None
        ) -> tuple[str, list[str]]:
            out, errs = real_run_debugfs(
                ext4_target, commands, write=write, work_dir=work_dir, redactor=redactor
            )
            if write and any("birdnet/model.bin" in str(c) for c in commands):
                return out, [*errs, "write: Could not allocate block in ext2 filesystem"]
            return out, errs

        with monkeypatch.context() as mp:
            mp.setattr(writer_child, "_run_debugfs_script", _failing_write_debugfs)
            with staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
                existing_station_id=ledger.generate_uuid7(),
                copy_models_into_data_dir=False,
            ) as staged:
                d1, plan1 = _make_plan(img1, staged)
                with pytest.raises(writer_child.WriterChildError):
                    writer_child.execute_write_plan(
                        plan1,
                        facts_reader=lambda: [d1],
                        _allow_sparse_file_for_tests=True,
                    )

        # Sub-case 2: source model file is truncated right AFTER the child's pre-write hash
        # check (before debugfs -w copies it), so debugfs exits 0 cleanly with no stderr,
        # but the medium holds a truncated model — uncached model read-back MUST catch it!
        img2 = _make_sparse(tmp_path / "disk2.raw")
        cached_model_path = prepared.models_dir / "birdnet" / "model.bin"
        orig_bytes = cached_model_path.read_bytes()

        def _truncate_before_write_debugfs(
            ext4_target: str, commands: Any, *, write: bool, work_dir: Path, redactor: Any = None
        ) -> tuple[str, list[str]]:
            if write and any("birdnet/model.bin" in str(c) for c in commands):
                cached_model_path.write_bytes(orig_bytes[:1024])
            return real_run_debugfs(
                ext4_target, commands, write=write, work_dir=work_dir, redactor=redactor
            )

        try:
            with monkeypatch.context() as mp:
                mp.setattr(writer_child, "_run_debugfs_script", _truncate_before_write_debugfs)
                with staging.stage_station(
                    spec,
                    spec.stations[0],
                    prepared=prepared,
                    gateway_login=gw,
                    existing_station_id=ledger.generate_uuid7(),
                    copy_models_into_data_dir=False,
                ) as staged:
                    d2, plan2 = _make_plan(img2, staged)
                    with pytest.raises(writer_child.ReadbackError):
                        writer_child.execute_write_plan(
                            plan2,
                            facts_reader=lambda: [d2],
                            _allow_sparse_file_for_tests=True,
                        )
        finally:
            cached_model_path.write_bytes(orig_bytes)

    def test_mc_two_ctrl_c_and_deadline_stop_hanging_inspection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M-C: two Ctrl-Cs and deadline both terminate a hanging inspection promptly."""
        from _provision import series, writer

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Inspect Hang 1", "Inspect Hang 2")
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="MC-1", by_path="pci-mc-lun0")

        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        inspect_lock = tmp_path / "inspect.lock"
        inspect_ready = tmp_path / "inspect.ready"

        # Stand-in sudo that holds an flock lock and sleeps 60s on --inspect (even ignoring
        # SIGTERM like root sudo, while passing stdin through to a watcher-aware script).
        fake_child = tmp_path / "hang_inspect_child.py"
        fake_child.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, sys, time\n"
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
            "from _provision import writer_child\n"
            "if '--watch-stdin' in sys.argv:\n"
            "    writer_child.start_parent_stdin_watcher()\n"
            f"lfd = os.open({str(inspect_lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(lfd, fcntl.LOCK_EX)\n"
            f"pathlib.Path({str(inspect_ready)!r}).write_text('ready')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        os.chmod(fake_child, 0o755)
        (fake_bin / "sudo").write_text(
            f"#!{sys.executable}\n"
            "import signal, subprocess, sys\n"
            "args = [a for a in sys.argv[1:] if a != '-n']\n"
            "if args and args[0] == '-v':\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "p = subprocess.Popen(args)\n"
            "raise SystemExit(p.wait())\n",
            encoding="utf-8",
        )
        os.chmod(fake_bin / "sudo", 0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(writer, "WRITER_CHILD_SCRIPT", fake_child)

        # Sub-case 1: 2nd Ctrl-C ends the hanging inspection cleanly without racing a wall clock.
        sig_counts = [0]
        phase = {"p": 0}
        real_start1 = time.monotonic()

        def _trigger_sigint_on_ready() -> None:
            t_end = time.monotonic() + 20.0
            while not inspect_ready.exists() and time.monotonic() < t_end:
                time.sleep(0.02)
            time.sleep(0.1)
            sig_counts[0] = 2

        bg = threading.Thread(target=_trigger_sigint_on_ready, daemon=True)
        bg.start()

        # Call write_many with inspector_runner=None so series.py's real _inspect_disk runs!
        result_box: dict[str, Any] = {}

        def _sleep_sigint(_dt: float) -> None:
            if phase["p"] == 0:
                phase["p"] = 1
                return
            if (time.monotonic() - real_start1) > 30.0:
                raise AssertionError(
                    "stand-in inspector did not start or stop within 30 s of real time"
                )
            time.sleep(0.05)

        def _worker_call() -> None:
            result_box["res"] = series.write_many(
                batch_file,
                source="readers",
                parallel=1,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [] if phase["p"] == 0 else [d1],
                confirm_fn=lambda _p: "y",
                sudo_session=series.SudoSession(
                    enabled=True, validate_fn=lambda: True, refresh_fn=lambda: True
                ),
                inspector_runner=None,
                output_stream=io.StringIO(),
                is_tty=False,
                settle_s=0.0,
                poll_interval_s=0.05,
                monotonic=lambda: 0.0,
                sleep_fn=_sleep_sigint,
                install_sigint_handler=False,
                interrupt_counter=sig_counts,
                max_wait_s=60.0,
                max_polls=1000,
                _allow_sparse_file_for_tests=False,
            )

        t_run = threading.Thread(target=_worker_call, daemon=True)
        t_run.start()
        t_run.join(timeout=25.0)
        assert not t_run.is_alive(), (
            "write_many hung past 25 s when inspection hung despite 2nd Ctrl-C"
        )
        assert inspect_ready.exists(), "stand-in inspector never started"
        assert "res" in result_box
        assert result_box["res"].exit_code == 130
        # Inspector child MUST be dead (lock released)!
        dead_by = time.monotonic() + 5.0
        while _is_lock_held(inspect_lock) and time.monotonic() < dead_by:
            time.sleep(0.02)
        assert not _is_lock_held(inspect_lock), "hung inspector child outlived 2nd Ctrl-C"

        # Sub-case 2: deadline alone (no Ctrl-C) stops a hanging inspection promptly!
        # Hold the fake clock at 0.0 until the stand-in inspector is confirmed running so
        # startup latency on a busy machine can never race the 1 s deadline.
        inspect_ready.unlink(missing_ok=True)
        inspect_lock.unlink(missing_ok=True)
        phase["p"] = 0
        now2 = {"t": 0.0}
        result_box2: dict[str, Any] = {}
        real_start2 = time.monotonic()

        def _sleep_deadline(_dt: float) -> None:
            if phase["p"] == 0:
                phase["p"] = 1
                return
            if not inspect_ready.exists():
                if (time.monotonic() - real_start2) > 30.0:
                    raise AssertionError(
                        "stand-in inspector did not start within 30 s of real time"
                    )
                time.sleep(0.05)
                return
            now2["t"] += 0.25
            time.sleep(0.02)

        def _worker_deadline() -> None:
            result_box2["res"] = series.write_many(
                batch_file,
                source="readers",
                parallel=1,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [] if phase["p"] == 0 else [d1],
                confirm_fn=lambda _p: "y",
                sudo_session=series.SudoSession(
                    enabled=True, validate_fn=lambda: True, refresh_fn=lambda: True
                ),
                inspector_runner=None,
                output_stream=io.StringIO(),
                is_tty=False,
                settle_s=0.0,
                poll_interval_s=0.05,
                monotonic=lambda: now2["t"],
                sleep_fn=_sleep_deadline,
                install_sigint_handler=False,
                interrupt_counter=[0],
                max_wait_s=1.0,
                max_polls=1000,
                _allow_sparse_file_for_tests=False,
            )

        t_dl = threading.Thread(target=_worker_deadline, daemon=True)
        t_dl.start()
        t_dl.join(timeout=25.0)
        assert not t_dl.is_alive(), "write_many hung past 25 s on 1 s deadline during inspection"
        assert inspect_ready.exists(), "stand-in inspector never started before deadline"
        assert "res" in result_box2
        assert result_box2["res"].exit_code != 0
        dead_by2 = time.monotonic() + 5.0
        while _is_lock_held(inspect_lock) and time.monotonic() < dead_by2:
            time.sleep(0.02)
        assert not _is_lock_held(inspect_lock), "hung inspector child outlived deadline"

    def test_la_unusable_labels_path_checked_early_and_summary_survives_late_failure(
        self, tmp_path: Path
    ) -> None:
        """L-A: bad --labels fails before confirmation; late failure still emits summary."""
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Labels Guard",)
        )
        # Sub-case 1: labels_out is an existing directory -> fails BEFORE confirmation!
        bad_dir = tmp_path / "already_a_dir"
        bad_dir.mkdir()
        confirm_called = {"n": 0}
        with pytest.raises(series.SeriesError):
            series.write_many(
                batch_file,
                source="readers",
                parallel=1,
                labels_out=bad_dir,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                confirm_fn=lambda _p: (confirm_called.__setitem__("n", 1), "y")[1],
                output_stream=io.StringIO(),
                is_tty=False,
                install_sigint_handler=False,
                max_polls=20,
                _allow_sparse_file_for_tests=True,
            )
        assert confirm_called["n"] == 0, "confirmation ran despite unusable --labels path"

        # Sub-case 2: labels_out becomes a directory AFTER confirmation (during write) ->
        # the summary MUST still be emitted and the run returns non-zero without losing it!
        late_labels = tmp_path / "late_labels.csv"
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="LA-1", by_path="pci-la-lun0")
        now = {"t": 0.0}
        phase = {"p": 0}

        def _child_break_labels(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            # Make labels destination unusable mid-run after confirmation succeeded!
            late_labels.mkdir(exist_ok=True)
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        out_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            labels_out=late_labels,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [] if phase["p"] == 0 else [d1],
            confirm_fn=lambda _p: "y",
            child_runner=_child_break_labels,
            output_stream=out_buf,
            json_mode=True,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (
                time.sleep(0.02),
                phase.__setitem__("p", 1),
                now.__setitem__("t", now["t"] + 0.25),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        events = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        assert any(e.get("event") == "summary" for e in events), (
            f"summary event was lost when labels write failed: {events}"
        )
        assert any(e.get("event") == "labels_error" for e in events)
        assert res.exit_code != 0

    def test_lb_german_sudo_locale_still_recognised_as_sudo_reauth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L-B: sudo calls set LC_ALL=C so de_DE.UTF-8 still triggers SudoAuthRequiredError."""
        from _provision import writer

        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        # Locale-aware stand-in sudo mirroring real GNU gettext / sudo(8) catalogue!
        (fake_bin / "sudo").write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "lc_all = os.environ.get('LC_ALL', '')\n"
            "lang = os.environ.get('LANGUAGE') or os.environ.get('LANG', '')\n"
            "if lc_all in {'C', 'POSIX'}:\n"
            "    sys.stderr.write('sudo: a password is required\\n')\n"
            "elif 'de' in lc_all.lower() or 'de' in lang.lower():\n"
            "    sys.stderr.write('sudo: Ein Passwort ist notwendig\\n')\n"
            "else:\n"
            "    sys.stderr.write('sudo: a password is required\\n')\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        os.chmod(fake_bin / "sudo", 0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("LANG", "de_DE.UTF-8")
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        monkeypatch.setenv("LANGUAGE", "de")

        with pytest.raises(writer.SudoAuthRequiredError):
            writer.run_sudo_inspector(Path("/dev/sdb"), sudo_non_interactive=True)

        dummy_plan = tmp_path / "plan.json"
        dummy_plan.write_text("{}", encoding="utf-8")
        with pytest.raises(writer.SudoAuthRequiredError):
            writer.run_sudo_writer_child(dummy_plan, sudo_non_interactive=True)

    def test_lc_deadline_emits_event_and_returns_nonzero_exit_code(self, tmp_path: Path) -> None:
        """L-C: reaching max_wait_s emits a deadline event and returns non-zero exit code."""
        from _provision import series

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Deadline Leftover",)
        )
        now = {"t": 0.0}
        out_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [],
            confirm_fn=lambda _p: "y",
            output_stream=out_buf,
            json_mode=True,
            poll_interval_s=1.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda dt: now.__setitem__("t", now["t"] + max(1.0, dt)),
            install_sigint_handler=False,
            max_wait_s=5.0,
            max_polls=50,
            _allow_sparse_file_for_tests=True,
        )
        events = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        assert any(e.get("event") == "deadline" for e in events), (
            f"missing deadline event on max_wait_s expiry: {events}"
        )
        assert res.exit_code != 0, f"expected non-zero exit code at deadline, got {res.exit_code}"
        assert res.left_over == ("Deadline Leftover",)
