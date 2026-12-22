"""Station-in-a-box system tests: Stage 2 release bundle on Debian 13 under systemd.

Covers ROADMAP Stage 2b (2) and ADR-0056 §6.2:
- R3: No microphone, said honestly (Recorder unit loads, is not started by the
  target, nothing the installer does stops one; box-only stand-in Recorder
  fixture verifies the installer's "recording again" check).
- R4(a): Fresh install into an empty root with offline stand-in models, units
  up, ``accept_station.py`` passes with ``--skip-recorder`` and fails strictly
  the named no-microphone checks (``recorder``, ``api``) without it.
- R4(b): Update to a second release (repacked under a second commit id without
  a second build) and idempotent re-run.
- R4(c): Update whose service fails after the switch rolls back automatically.
- R4(d): Manual ``rollback`` and idempotency.
- R4(e): Hard container ``SIGKILL`` and restart at three points: during unpack,
  after the switch, and after a pre-switch migration.
- R4(f): Update across a schema change and back (both synthetic ``N -> N+1 -> N``
  and the real latest migration ``N-1 -> N -> N-1`` with ``--restore-database``).
- R5: Known product defects (ADR-0056 F5a and F11) captured as strict,
  ``raises=AssertionError`` ``xfail`` tests whose setup runs outside the xfail body.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    ASSETS_DIR,
    EXPECTED_BOX_FAILURES_WITHOUT_SKIP_RECORDER,
    BoxError,
    StationBox,
    classify_accept_station_result,
    reap_process,
)

from tests.box.conftest import BoxBundles

pytestmark = pytest.mark.box

_BOX_RECORDER_INSTANCE = "0869-0389-00000000BOX1"
_BOX_HOOK_PATH = "/run/box-hooks:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _bootstrap_release_a(box: StationBox, bundles: BoxBundles) -> tuple[str, str]:
    """Prepare an empty station root and install Release A with offline stand-in models."""
    box.prepare_empty_station_root()
    tar_a = box.stage_tarball(bundles.release_a.tarball_path)
    cache = box.stage_models_cache(bundles.models_cache)
    box.init_station_env()

    rc, doc, res = box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    if (
        rc != 0
        or doc.get("ok") is not True
        or doc.get("release_id") != bundles.release_a.release_id
    ):
        raise BoxError(f"Release A bootstrap failed (exit {rc}): {res.stdout}\n{res.stderr}")
    return tar_a, cache


def _read_db_state(box: StationBox) -> dict[str, Any]:
    """Read SQLite ``user_version``, columns, probe table, and station id as ``silvasonic``."""
    py = (
        "import json, sqlite3\n"
        "uri = 'file:/var/lib/silvasonic/database/silvasonic.db?mode=ro'\n"
        "con = sqlite3.connect(uri, uri=True)\n"
        "try:\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        '    q_probe = "SELECT name FROM sqlite_master '
        "WHERE type='table' AND name='_box_schema_probe'\"\n"
        "    probe = con.execute(q_probe).fetchone() is not None\n"
        "    probe_note = (\n"
        "        con.execute('SELECT note FROM _box_schema_probe LIMIT 1').fetchone()[0]\n"
        "        if probe else None\n"
        "    )\n"
        "    rec_cols = [r[1] for r in con.execute('PRAGMA table_info(recordings)').fetchall()]\n"
        "    q_station = \"SELECT value FROM settings WHERE section = 'station'\"\n"
        "    row = con.execute(q_station).fetchone()\n"
        "    station_id = json.loads(row[0]).get('id') if row else None\n"
        "    print(json.dumps({'user_version': ver, 'probe': probe, "
        "'probe_note': probe_note, 'station_id': station_id, 'rec_cols': rec_cols}))\n"
        "finally:\n"
        "    con.close()\n"
    )
    res = box.exec(
        ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B", "-c", py],
        check=True,
    )
    parsed: dict[str, Any] = json.loads(res.stdout.strip())
    return parsed


def _install_kill_hook(
    box: StationBox,
    *,
    binary_name: str,
    real_binary: str,
    config: Mapping[str, str],
) -> str:
    """Place ``kill_hook.sh`` and ``<binary_name>.conf`` inside ephemeral ``/run/box-hooks/``.

    Writing configuration into ``/run/box-hooks/<binary_name>.conf`` ensures the
    hook still reads its settings when ``install._run_tool`` scrubs the
    environment to ``_minimal_user_env()`` for ``runuser`` (H1).
    """
    box.exec(["test", "-x", real_binary], check=True)
    hook_text = (ASSETS_DIR / "kill_hook.sh").read_text(encoding="utf-8")
    hook_path = f"/run/box-hooks/{binary_name}"
    box.write_file(hook_path, hook_text, mode=0o755, owner="root:root")

    conf_lines = [f"BOX_HOOK_REAL={shlex.quote(real_binary)}"]
    for key, value in sorted(config.items()):
        conf_lines.append(f"{key}={shlex.quote(value)}")
    box.write_file(f"{hook_path}.conf", "\n".join(conf_lines) + "\n", mode=0o644, owner="root:root")
    return hook_path


def test_case_a_fresh_install_units_acceptance_and_recorder_honesty(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R3 & R4(a): empty root -> offline models install -> units up -> accept_station.py."""
    station_box.prepare_empty_station_root()
    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    station_box.init_station_env()

    # Empty offline cache must refuse (exit 4) without attempting a network download.
    station_box.exec(["install", "-d", "-m", "0700", "/root/empty-models-cache"], check=True)
    rc_empty, doc_empty, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", "/root/empty-models-cache", tar_a]
    )
    assert rc_empty == 4, doc_empty
    assert doc_empty.get("ok") is False
    assert "offline" in str(doc_empty.get("error", "")).lower()

    # Install with populated stand-in offline models cache.
    rc, doc, res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0, f"install failed: {res.stdout}\n{res.stderr}"
    assert doc.get("ok") is True
    assert doc.get("stage") == 2
    assert doc.get("release_id") == box_bundles.release_a.release_id
    assert doc.get("models", {}).get("offline") is True
    assert doc.get("models", {}).get("fetched") == 2

    # Staged stand-in model files exist under data root owned by silvasonic.
    station_box.exec(
        ["test", "-f", "/var/lib/silvasonic/models/birdnet/box-standin-direct.onnx"],
        check=True,
    )
    station_box.exec(
        ["test", "-f", "/var/lib/silvasonic/models/birdnet/box-standin-member.tflite"],
        check=True,
    )

    # The generated encryption key reaches the services that load it as a credential.
    for unit in ("silvasonic-controller.service", "silvasonic-processor.service"):
        station_box.exec(["test", "-s", f"/run/credentials/{unit}/encryption-key"], check=True)

    # R3: Recorder unit loads, is not wanted by silvasonic.target, and is not started.
    rec_props = station_box.unit_properties(
        f"silvasonic-recorder@{_BOX_RECORDER_INSTANCE}.service",
        ["LoadState", "ActiveState"],
    )
    assert rec_props.get("LoadState") == "loaded", rec_props
    assert rec_props.get("ActiveState") == "inactive", rec_props

    target_props = station_box.unit_properties("silvasonic.target", ["Wants", "ActiveState"])
    assert target_props.get("ActiveState") == "active", target_props
    assert "silvasonic-recorder" not in target_props.get("Wants", ""), target_props
    active_recorders = [
        row
        for row in station_box.list_units("silvasonic-recorder@*.service")
        if row.active == "active"
    ]
    assert active_recorders == [], active_recorders

    # R4(a): accept_station.py passes cleanly with --skip-recorder.
    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    acc_summary = classify_accept_station_result(acc_doc)
    assert acc_rc == 0, (acc_summary, acc_doc)
    assert acc_summary.ok is True
    assert acc_summary.skipped == frozenset({"recorder"})
    assert acc_summary.failed == frozenset()

    # R4(a) & R3 honesty: without --skip-recorder, ONLY the two no-microphone checks fail.
    full_rc, full_doc, _ = station_box.run_accept_station(skip_recorder=False, window_s=5)
    full_summary = classify_accept_station_result(
        full_doc, expected_box_failures=EXPECTED_BOX_FAILURES_WITHOUT_SKIP_RECORDER
    )
    assert full_rc == 1
    assert full_summary.failed == EXPECTED_BOX_FAILURES_WITHOUT_SKIP_RECORDER, full_summary
    assert full_summary.unexpected_failures == frozenset(), full_summary


def test_case_b_update_to_second_bundle_and_standin_recorder(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R2, R3 & R4(b): update to second commit id, check stand-in Recorder & idempotency."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_b = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=False)

    # Box-only stand-in Recorder fixture proves installer's "recording again" check (R3, M2).
    rec_unit = station_box.install_standin_recorder(_BOX_RECORDER_INSTANCE)
    pid_before = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )

    # Read-only and dry-run installer invocations never stop or restart a Recorder.
    st_rc, st_doc, _ = station_box.run_installer(["status"])
    assert st_rc == 0 and st_doc.get("current") == box_bundles.release_a.release_id
    dry_rc, dry_doc, _ = station_box.run_installer(
        ["--dry-run", "install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert dry_rc == 0 and dry_doc.get("ok") is True
    assert (
        station_box.assert_standin_recording(
            _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
        )
        == pid_before
    )

    # Live update from Release A -> Release B.
    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert up_rc == 0, f"update failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("ok") is True
    assert up_doc.get("release_id") == box_bundles.release_b.release_id
    assert up_doc.get("previous_release") == box_bundles.release_a.release_id
    assert up_doc.get("restarted_units") == [rec_unit]

    pid_after_update = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_b.release_id
    )
    assert pid_after_update != pid_before

    # Re-running install on the already-current release must NOT stop or restart the Recorder.
    conv_rc, conv_doc, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert conv_rc == 0 and conv_doc.get("ok") is True
    assert conv_doc.get("already_current") is True
    assert conv_doc.get("restarted_units") == []
    assert (
        station_box.assert_standin_recording(
            _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_b.release_id
        )
        == pid_after_update
    )

    # Stop the stand-in fixture and verify accept_station.py passes on Release B.
    station_box.exec(["systemctl", "stop", rec_unit], check=True)
    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


def test_case_c_failed_service_after_switch_rolls_back_automatically(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R3, R4(c) & M2: failed service rolls back and leaves the active Recorder recording on A."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_bad = station_box.stage_tarball(
        box_bundles.release_b_failing.tarball_path, refresh_scripts=False
    )

    rec_unit = station_box.install_standin_recorder(_BOX_RECORDER_INSTANCE)
    station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )

    rc, doc, _ = station_box.run_installer(
        [
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            "--check-timeout",
            "20",
            tar_bad,
        ]
    )
    assert rc == 5, doc
    assert doc.get("ok") is False
    assert doc.get("rolled_back") is True
    assert doc.get("failed_unit") == "silvasonic-api.service"

    # Station returned to Release A and the stand-in Recorder is still active & recording on A.
    st_rc, st_doc, _ = station_box.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == box_bundles.release_a.release_id
    station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )

    station_box.exec(["systemctl", "stop", rec_unit], check=True)
    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


def test_case_d_manual_rollback(station_box: StationBox, box_bundles: BoxBundles) -> None:
    """R3, R4(d) & M2: manual rollback returns to A, keeps Recorder recording, and is idempotent."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_b = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=False)

    rec_unit = station_box.install_standin_recorder(_BOX_RECORDER_INSTANCE)
    pid_a = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )

    up_rc, up_doc, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert up_rc == 0 and up_doc.get("release_id") == box_bundles.release_b.release_id
    pid_b = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_b.release_id
    )
    assert pid_b != pid_a

    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback"])
    assert rb_rc == 0, f"rollback failed: {rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("ok") is True
    assert rb_doc.get("release_id") == box_bundles.release_a.release_id
    assert rb_doc.get("changed") is True
    pid_after_rb = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )
    assert pid_after_rb != pid_b

    # Repeating rollback converges with changed=False and must NOT stop or restart the Recorder.
    rb2_rc, rb2_doc, _ = station_box.run_installer(["rollback"])
    assert rb2_rc == 0 and rb2_doc.get("ok") is True
    assert rb2_doc.get("changed") is False
    assert rb2_doc.get("release_id") == box_bundles.release_a.release_id
    assert (
        station_box.assert_standin_recording(
            _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
        )
        == pid_after_rb
    )

    station_box.exec(["systemctl", "stop", rec_unit], check=True)
    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


def test_case_e1_hard_kill_during_unpack_and_restart(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R4(e.1): hard SIGKILL during unpack -> restart keeps Release A -> re-run reaches B."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_b = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=False)
    rel_b_id = box_bundles.release_b.release_id

    proc = station_box.spawn_exec(
        [
            "python3",
            "-I",
            "/root/silvasonic-release/install.py",
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            tar_b,
        ]
    )
    try:
        wait_res = station_box.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-box/box_event_wait.py",
                "wait-unpack",
                "/opt/silvasonic/releases",
                rel_b_id,
                "--timeout",
                "60",
            ],
            timeout=75.0,
            check=True,
        )
        assert "EVENT:UNPACK_STARTED" in wait_res.stdout
        station_box.hard_kill()
    finally:
        reap_process(proc)

    # Restart container: prove the kill genuinely landed mid-unpack (L2) and Release A boots.
    station_box.start_again(boot_timeout=60.0)
    station_box.wait_for_unit("silvasonic.target", state="active", timeout=60.0)

    staging_check = station_box.exec(
        ["sh", "-eu", "-c", f"ls -1d /opt/silvasonic/releases/.staging-{rel_b_id}-*"],
        check=True,
    )
    assert f".staging-{rel_b_id}-" in staging_check.stdout
    final_dir_absent = station_box.exec(
        ["test", "!", "-e", f"/opt/silvasonic/releases/{rel_b_id}"],
        check=False,
    )
    assert final_dir_absent.returncode == 0, "unpack finished before SIGKILL landed"

    st_rc, st_doc, _ = station_box.run_installer(["status"])
    assert st_rc == 0 and st_doc.get("current") == box_bundles.release_a.release_id

    # Re-running install converges cleanly to Release B.
    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert up_rc == 0, f"re-run install failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == rel_b_id

    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


def test_case_e2_hard_kill_after_switch_and_restart(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R4(e.2): hard SIGKILL right after current switches to B -> restart & re-run converge."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_b = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=False)

    _install_kill_hook(
        station_box,
        binary_name="systemctl",
        real_binary="/usr/bin/systemctl",
        config={
            "BOX_HOOK_SYMLINK_PATH": "/opt/silvasonic/current",
            "BOX_HOOK_SYMLINK_TARGET": f"releases/{box_bundles.release_b.release_id}",
            "BOX_HOOK_READY_FILE": "/run/box-kill-ready",
        },
    )
    proc = station_box.spawn_exec(
        [
            "python3",
            "-I",
            "/root/silvasonic-release/install.py",
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            tar_b,
        ],
        env={"PATH": _BOX_HOOK_PATH},
    )
    try:
        wait_res = station_box.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-box/box_event_wait.py",
                "wait-file",
                "/run/box-kill-ready",
                "--timeout",
                "90",
            ],
            timeout=105.0,
            check=True,
        )
        assert "EVENT:READY" in wait_res.stdout
        station_box.hard_kill()
    finally:
        reap_process(proc)

    # Restart container: current already points to B and services come up on B.
    station_box.start_again(boot_timeout=60.0)
    station_box.wait_for_unit("silvasonic.target", state="active", timeout=60.0)
    st_rc, st_doc, _ = station_box.run_installer(["status"])
    assert st_rc == 0 and st_doc.get("current") == box_bundles.release_b.release_id

    # Re-running install clears stage2_start_pending and converges host files cleanly.
    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert up_rc == 0, f"converge after switch kill failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == box_bundles.release_b.release_id

    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


def _kill_after_pre_switch_migration(box: StationBox, bundles: BoxBundles) -> tuple[str, str]:
    """Run an interrupted schema-upgrade install and SIGKILL right after migration commits."""
    _, cache = _bootstrap_release_a(box, bundles)
    tar_schema = box.stage_tarball(bundles.release_b_schema.tarball_path, refresh_scripts=False)

    # Pre-seed 3 older dummy backups so _prune_db_backups always invokes runuser right
    # after _save_last_migration_record wrote /opt/silvasonic/last-migration.json and
    # strictly before current switches away from Release A.
    for idx in (1, 2, 3):
        box.write_file(
            f"/var/lib/silvasonic/database/silvasonic.db.pre-migration-20260101T00000{idx}Z",
            "older-backup-placeholder\n",
            mode=0o644,
            owner="silvasonic:silvasonic",
        )

    _install_kill_hook(
        box,
        binary_name="runuser",
        real_binary="/usr/sbin/runuser",
        config={
            "BOX_HOOK_TRIGGER_FILE": "/opt/silvasonic/last-migration.json",
            "BOX_HOOK_READY_FILE": "/run/box-kill-ready",
        },
    )
    proc = box.spawn_exec(
        [
            "python3",
            "-I",
            "/root/silvasonic-release/install.py",
            "install",
            "--offline-models",
            "--models-cache",
            cache,
            tar_schema,
        ],
        env={"PATH": _BOX_HOOK_PATH},
    )
    try:
        wait_res = box.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-box/box_event_wait.py",
                "wait-file",
                "/run/box-kill-ready",
                "--timeout",
                "90",
            ],
            timeout=105.0,
            check=True,
        )
        if "EVENT:READY" not in wait_res.stdout:
            raise BoxError(f"kill hook never triggered: {wait_res.stdout}\n{wait_res.stderr}")
        box.hard_kill()
    finally:
        reap_process(proc)
    return tar_schema, cache


@pytest.fixture
def box_killed_after_migration(
    station_box: StationBox, box_bundles: BoxBundles
) -> tuple[StationBox, str, str]:
    """Setup fixture for R4(e.3) & F5a: kill after pre-switch migration, then reboot.

    Runs outside any ``xfail`` body and raises ``BoxError`` on any setup/harness
    mismatch so a broken harness becomes a test ERROR rather than a false XFAIL (M1).
    """
    tar_schema, cache = _kill_after_pre_switch_migration(station_box, box_bundles)
    station_box.start_again(boot_timeout=60.0)

    st_rc, st_doc, _ = station_box.run_installer(["status"])
    if st_rc != 0 or st_doc.get("current") != box_bundles.release_a.release_id:
        raise BoxError(
            f"kill did not land before switch: status rc={st_rc}, current={st_doc.get('current')!r}"
        )
    db_mid = _read_db_state(station_box)
    if db_mid["user_version"] != box_bundles.release_b_schema.min_schema_version:
        raise BoxError(
            f"kill did not land after migration: DB user_version={db_mid['user_version']!r}, "
            f"expected {box_bundles.release_b_schema.min_schema_version!r}"
        )

    mig_props = station_box.unit_properties(
        "silvasonic-database-migrate.service", ["ActiveState", "Result", "ExecMainStatus"]
    )
    if mig_props.get("ActiveState") == "failed" and mig_props.get("ExecMainStatus") != "4":
        raise BoxError(
            "silvasonic-database-migrate.service failed with unexpected exit code "
            f"(expected 4/EXIT_NEWER): {mig_props}"
        )
    return station_box, tar_schema, cache


def test_case_e3_hard_kill_after_migration_recovers_on_rerun(
    box_killed_after_migration: tuple[StationBox, str, str],
    box_bundles: BoxBundles,
) -> None:
    """R4(e.3): SIGKILL after pre-switch migration -> restart -> re-run adopts and converges."""
    station_box, tar_schema, cache = box_killed_after_migration

    # Re-running install adopts the incomplete last-migration.json and completes the switch.
    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up_rc == 0, f"re-run after migration kill failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == box_bundles.release_b_schema.release_id

    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Product defect ADR-0056 F5(a): no silvasonic-database-recover.service exists yet; "
        "after a hard kill between pre-switch migration and current switch, booting Release A "
        "against the migrated N+1 database fails silvasonic-database-migrate.service with "
        "exit 4 (EXIT_NEWER) and leaves all 5 DB-client services down until operator intervention."
    ),
)
def test_defect_adr0056_f5a_unattended_boot_after_kill_between_migration_and_switch(
    box_killed_after_migration: tuple[StationBox, str, str],
) -> None:
    """R5 strict xfail: unattended boot after kill between migration and switch (ADR-0056 F5a)."""
    station_box, _, _ = box_killed_after_migration
    mig_props = station_box.unit_properties(
        "silvasonic-database-migrate.service", ["ActiveState", "Result", "ExecMainStatus"]
    )
    api_props = station_box.unit_properties("silvasonic-api.service", ["ActiveState"])
    assert mig_props.get("ActiveState") == "active", mig_props
    assert api_props.get("ActiveState") == "active", api_props


@pytest.fixture
def box_truly_empty_staged(
    station_box: StationBox, box_bundles: BoxBundles
) -> tuple[StationBox, str, str]:
    """Stage bundle and offline cache on a truly empty Debian 13 root (no user/data/gateway.env)."""
    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    return station_box, tar_a, cache


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Product defect ADR-0056 F11: the bundle cannot yet provision a truly empty root alone "
        "(no sysusers.d for user silvasonic, no tmpfiles data root before install, and no "
        "gateway login command before P3/P4); install.py refuses without pre-created host state."
    ),
)
def test_defect_adr0056_f11_install_into_truly_empty_root(
    box_truly_empty_staged: tuple[StationBox, str, str],
) -> None:
    """R5 strict xfail: bundle installs into a truly empty Debian 13 root without pre-setup."""
    station_box, tar_a, cache = box_truly_empty_staged
    rc, doc, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0 and doc.get("ok") is True, doc


def _seed_continuity_data(station_box: StationBox) -> str:
    """Seed deterministic recordings, detections, and settings rows; return snapshot JSON path."""
    res = station_box.exec(
        [
            "runuser",
            "-u",
            "silvasonic",
            "--",
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-box/box_db_continuity.py",
            "seed",
            "--database",
            "/var/lib/silvasonic/database/silvasonic.db",
        ],
        check=True,
    )
    snapshot_path = "/root/box-continuity-expected.json"
    station_box.write_file(snapshot_path, res.stdout, mode=0o600, owner="root:root")
    return snapshot_path


def _verify_continuity_data(station_box: StationBox, expected_path: str) -> None:
    """Assert seeded recordings, detections, and settings survived intact (M1)."""
    station_box.exec(
        [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-box/box_db_continuity.py",
            "verify",
            "--database",
            "/var/lib/silvasonic/database/silvasonic.db",
            "--expected",
            expected_path,
        ],
        check=True,
    )


def test_case_f_update_across_schema_change_and_rollback(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R4(f) & M1: update N -> N+1, rollback --restore-database to N, and update again to N+1."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_schema = station_box.stage_tarball(
        box_bundles.release_b_schema.tarball_path, refresh_scripts=False
    )

    schema_n = box_bundles.release_a.min_schema_version
    db_before = _read_db_state(station_box)
    assert db_before["user_version"] == schema_n
    assert db_before["probe"] is False
    station_id_before = db_before["station_id"]
    assert station_id_before is not None

    expected_data = _seed_continuity_data(station_box)

    # Update across schema change N -> N + 1.
    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up_rc == 0, f"schema upgrade install failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == box_bundles.release_b_schema.release_id

    db_after = _read_db_state(station_box)
    assert db_after["user_version"] == schema_n + 1
    assert db_after["probe"] is True
    assert db_after["probe_note"] == "migrated"
    assert db_after["station_id"] == station_id_before
    _verify_continuity_data(station_box, expected_data)

    acc_up_rc, acc_up_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_up_rc == 0 and acc_up_doc.get("ok") is True, acc_up_doc

    # Rollback without explicit DB choice must refuse (exit 3, D5).
    ref_rc, ref_doc, _ = station_box.run_installer(["rollback"])
    assert ref_rc == 3, ref_doc
    assert ref_doc.get("requires_choice") is True

    # Rollback with --restore-database sets aside N+1 DB and restores schema-N backup.
    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb_rc == 0, f"schema rollback failed: {rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("ok") is True
    assert rb_doc.get("release_id") == box_bundles.release_a.release_id
    assert rb_doc.get("database_restored") is True

    db_restored = _read_db_state(station_box)
    assert db_restored["user_version"] == schema_n
    assert db_restored["probe"] is False
    assert db_restored["station_id"] == station_id_before
    _verify_continuity_data(station_box, expected_data)

    # Verify a non-destructive .rollback-* set-aside database was kept.
    set_aside = station_box.exec(
        ["sh", "-eu", "-c", "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-*"],
        check=True,
    )
    assert set_aside.stdout.strip()

    acc_rb_rc, acc_rb_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rb_rc == 0 and acc_rb_doc.get("ok") is True, acc_rb_doc

    # ADR-0056 §6.2: update again across the same move (past last-migration.json and .rollback-*).
    up2_rc, up2_doc, up2_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up2_rc == 0, f"second schema upgrade failed: {up2_res.stdout}\n{up2_res.stderr}"
    assert up2_doc.get("release_id") == box_bundles.release_b_schema.release_id
    db_again = _read_db_state(station_box)
    assert db_again["user_version"] == schema_n + 1
    assert db_again["station_id"] == station_id_before
    _verify_continuity_data(station_box, expected_data)

    acc_up2_rc, acc_up2_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_up2_rc == 0 and acc_up2_doc.get("ok") is True, acc_up2_doc


def test_case_f_real_previous_schema_version_migrates_to_head(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R4(f) & M1: real schema N-1 -> N -> N-1 -> N with product migrator and seeded rows.

    Builds the N-1 database using ``release_prev``'s own
    ``silvasonic.core.database.migrate`` module as ``silvasonic``, seeds real rows
    in ``recordings``, ``detections``, and ``settings``, and proves identical data
    after ``N-1 -> N``, after ``rollback --restore-database``, and after a second
    install of ``release_a``. Note (L2): ``release_prev`` carries head Python code
    with migration ``N`` dropped, so post-rollback ``accept_station.py`` with
    matching code and schema is proved by
    ``test_case_f_update_across_schema_change_and_rollback``.
    """
    schema_n = box_bundles.release_a.min_schema_version
    if schema_n < 2 or box_bundles.release_prev is None:
        pytest.skip("requires at least 2 real SQL migrations")

    station_box.prepare_empty_station_root()
    tar_prev = station_box.stage_tarball(box_bundles.release_prev.tarball_path)
    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path, refresh_scripts=False)
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    station_box.init_station_env()

    # Install release_prev (schema N-1) with --no-start-target first so we run its own migrator.
    prev_rc, prev_doc, prev_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, "--no-start-target", tar_prev]
    )
    assert prev_rc == 0 and prev_doc.get("ok") is True, f"{prev_res.stdout}\n{prev_res.stderr}"

    # Build the real N-1 database using release_prev's own product migrator as `silvasonic`.
    station_box.exec(
        [
            "install",
            "-d",
            "-m",
            "0755",
            "-o",
            "silvasonic",
            "-g",
            "silvasonic",
            "/var/lib/silvasonic/database",
        ],
        check=True,
    )
    prev_python = f"/opt/silvasonic/releases/{box_bundles.release_prev.release_id}/venv/bin/python"
    station_box.exec(
        [
            "runuser",
            "-u",
            "silvasonic",
            "--",
            prev_python,
            "-I",
            "-B",
            "-m",
            "silvasonic.core.database.migrate",
            "--database",
            "/var/lib/silvasonic/database/silvasonic.db",
        ],
        check=True,
    )
    db_pre = _read_db_state(station_box)
    assert db_pre["user_version"] == schema_n - 1
    pre_cols = set(db_pre["rec_cols"])

    expected_data = _seed_continuity_data(station_box)

    # Upgrade release_prev -> release_a: runs real migration N-1 -> N over real rows + backup.
    rc, doc, res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0, f"install over N-1 DB failed: {res.stdout}\n{res.stderr}"
    assert doc.get("ok") is True
    db_head = _read_db_state(station_box)
    assert db_head["user_version"] == schema_n
    _verify_continuity_data(station_box, expected_data)

    backups = station_box.exec(
        ["sh", "-eu", "-c", "ls -1 /var/lib/silvasonic/database/silvasonic.db.pre-migration-*"],
        check=True,
    )
    assert backups.stdout.strip()

    acc_rc, acc_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc_rc == 0 and acc_doc.get("ok") is True, acc_doc

    # Cross the real migration backwards: bare rollback must refuse, --restore-database succeeds.
    ref_rc, ref_doc, _ = station_box.run_installer(["rollback"])
    assert ref_rc == 3 and ref_doc.get("requires_choice") is True, ref_doc

    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb_rc == 0, f"real-schema rollback failed: {rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("ok") is True
    assert rb_doc.get("release_id") == box_bundles.release_prev.release_id
    assert rb_doc.get("database_restored") is True

    db_back = _read_db_state(station_box)
    assert db_back["user_version"] == schema_n - 1
    assert set(db_back["rec_cols"]) == pre_cols
    _verify_continuity_data(station_box, expected_data)

    set_aside = station_box.exec(
        ["sh", "-eu", "-c", "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-*"],
        check=True,
    )
    assert set_aside.stdout.strip()

    # ADR-0056 §6.2: update again to release_a across the real migration after rollback.
    rc2, doc2, res2 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc2 == 0, f"second install of release_a failed: {res2.stdout}\n{res2.stderr}"
    assert doc2.get("ok") is True
    db_head2 = _read_db_state(station_box)
    assert db_head2["user_version"] == schema_n
    _verify_continuity_data(station_box, expected_data)

    acc2_rc, acc2_doc, _ = station_box.run_accept_station(skip_recorder=True, window_s=5)
    assert acc2_rc == 0 and acc2_doc.get("ok") is True, acc2_doc
