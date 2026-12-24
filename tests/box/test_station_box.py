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
- R5 / ADR-0056 P3: F11 (install into a truly empty Debian 13 root) now passes
  with ``sysusers.d``/``tmpfiles.d`` and refuses missing ``gateway.env`` (P4)
  before changing anything, plus P3 cases for operator-only ``station.env``,
  deviating paths + network helper across restart, and Recorder critical chain.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box import (
    ASSETS_DIR,
    EXPECTED_BOX_FAILURES_WITHOUT_SKIP_RECORDER,
    BoxError,
    StationBox,
    classify_accept_station_result,
    derive_second_commit,
    read_bundle_info,
    reap_process,
    repack_bundle,
)

from tests.box.conftest import REPO_ROOT, BoxBundles

pytestmark = pytest.mark.box

_BOX_RECORDER_INSTANCE = "0869-0389-00000000BOX1"
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"
_BOX_HOOK_PATH = "/run/box-hooks:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
LEGACY_PRE_P2_TAG = "v0.9.5"
LEGACY_PRE_P3_COMMIT = "156a7291010b6090fb6b9cfc8bbd3ab18d0bafa1"
LEGACY_PRE_P4_COMMIT = "a2bcc9dac792c11140a5e995f9f81ec62f3e7853"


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


def _read_db_state(box: StationBox, database: str = _STATION_DB) -> dict[str, Any]:
    """Read SQLite ``user_version``, columns, probe table, and station id as ``silvasonic``."""
    py = (
        "import json, sqlite3\n"
        f"uri = 'file:{database}?mode=ro'\n"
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


def _assert_accepted(box: StationBox) -> None:
    """The station passes its own acceptance; a failure names the check and its issues."""
    rc, doc, _ = box.run_accept_station(skip_recorder=True, window_s=5)
    failed = [check for check in doc["checks"] if not check.get("ok")]
    assert rc == 0 and doc.get("ok") is True, json.dumps(failed, indent=1)


#: How long an install may take to reach a kill point. It takes 75 s on an idle machine and
#: flushes every file it unpacks, so a busy disk stretches it; the bound only catches a hang.
_KILL_POINT_TIMEOUT_S = 300


def _wait_for_kill_point(box: StationBox) -> None:
    """Block until the kill hook of a running install reports that its point is reached."""
    res = box.exec(
        [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-box/box_event_wait.py",
            "wait-file",
            "/run/box-kill-ready",
            "--timeout",
            str(_KILL_POINT_TIMEOUT_S),
        ],
        timeout=_KILL_POINT_TIMEOUT_S + 15.0,
        check=True,
    )
    if "EVENT:READY" not in res.stdout:
        raise BoxError(f"kill hook never triggered: {res.stdout}\n{res.stderr}")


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

    # The time limit the installer puts on its transient migration unit is the service manager's:
    # it ends a hanging migration although the installer that waited for it was killed.
    station_box.exec(
        [
            "sh",
            "-c",
            "systemd-run --wait --pipe --quiet --service-type=oneshot --unit=box-time-limit "
            "-p TimeoutStartSec=2s sleep 60 & client=$!; sleep 1; kill -KILL $client; sleep 3",
        ],
        check=True,
    )
    limit = station_box.exec(["systemctl", "show", "box-time-limit", "-p", "Result"], check=True)
    assert limit.stdout.strip() == "Result=timeout", limit.stdout
    station_box.exec(["systemctl", "reset-failed", "box-time-limit"], check=True)

    # As on a real host only our Caddy runs: a second one would share port 80 with it.
    caddy_api = station_box.exec(["systemctl", "is-enabled", "caddy-api.service"], check=False)
    assert caddy_api.stdout.strip() == "disabled", caddy_api.stdout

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
    _assert_accepted(station_box)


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
    _assert_accepted(station_box)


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
    assert rb_doc.get("current") == box_bundles.release_a.release_id
    assert rb_doc.get("changed") is True
    pid_after_rb = station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )
    assert pid_after_rb != pid_b

    # Repeating rollback converges with changed=False and must NOT stop or restart the Recorder.
    rb2_rc, rb2_doc, _ = station_box.run_installer(["rollback"])
    assert rb2_rc == 0 and rb2_doc.get("ok") is True
    assert rb2_doc.get("changed") is False
    assert rb2_doc.get("current") == box_bundles.release_a.release_id
    assert (
        station_box.assert_standin_recording(
            _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
        )
        == pid_after_rb
    )

    station_box.exec(["systemctl", "stop", rec_unit], check=True)
    _assert_accepted(station_box)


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

    _assert_accepted(station_box)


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
        _wait_for_kill_point(station_box)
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

    _assert_accepted(station_box)


def _kill_after_pre_switch_migration(box: StationBox, bundles: BoxBundles) -> tuple[str, str]:
    """Run an interrupted schema-upgrade install and SIGKILL right after migration commits."""
    _, cache = _bootstrap_release_a(box, bundles)
    tar_schema = box.stage_tarball(bundles.release_b_schema.tarball_path, refresh_scripts=False)

    # Fresh Release A bootstrap starts from user_version == 0, which writes no migration
    # journal. During the N -> N+1 install, the transient systemd-run migration commits and
    # writes migration-journal.json; the installer then calls runuser to verify the new
    # PRAGMA user_version before switching current: that runuser call is the kill point.
    journal_path = "/var/lib/silvasonic/database/migration-journal.json"
    box.exec(["test", "!", "-e", journal_path], check=True)

    _install_kill_hook(
        box,
        binary_name="runuser",
        real_binary="/usr/sbin/runuser",
        config={
            "BOX_HOOK_TRIGGER_FILE": journal_path,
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
        _wait_for_kill_point(box)
        box.hard_kill()
    finally:
        reap_process(proc)
    return tar_schema, cache


def test_case_e3_hard_kill_after_migration_recovers_on_boot_and_on_rerun(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """R4(e.3) & ADR-0056 F5a: SIGKILL between migration and switch.

    The station comes back on its own on Release A, whose database the recover unit
    restores, and a re-run of the installer then reaches the new release.
    """
    tar_schema, cache = _kill_after_pre_switch_migration(station_box, box_bundles)
    station_box.start_again(boot_timeout=60.0)
    station_box.wait_for_unit("silvasonic.target", state="active", timeout=60.0)

    st_rc, st_doc, _ = station_box.run_installer(["status"])
    assert st_rc == 0
    assert st_doc.get("current") == box_bundles.release_a.release_id, "kill landed after switch"

    # The set-aside database proves that the kill landed after the migration committed.
    set_aside = station_box.exec(
        [
            "sh",
            "-eu",
            "-c",
            "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-*"
            " | grep -vE -- '-(wal|shm)$'",
        ],
        check=True,
    ).stdout.split()
    assert len(set_aside) == 1, set_aside
    new_version = box_bundles.release_b_schema.min_schema_version
    assert _read_db_state(station_box, set_aside[0])["user_version"] == new_version
    assert _read_db_state(station_box)["user_version"] == box_bundles.release_a.min_schema_version
    _assert_accepted(station_box)

    up_rc, up_doc, up_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up_rc == 0, f"re-run after migration kill failed: {up_res.stdout}\n{up_res.stderr}"
    assert up_doc.get("release_id") == box_bundles.release_b_schema.release_id
    assert _read_db_state(station_box)["user_version"] == new_version
    _assert_accepted(station_box)


@pytest.fixture
def box_truly_empty_staged(
    station_box: StationBox, box_bundles: BoxBundles
) -> tuple[StationBox, str, str]:
    """Stage bundle and offline cache on a truly empty Debian 13 root (no user/data/gateway.env)."""
    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    return station_box, tar_a, cache


def _write_gateway_env(box: StationBox, *, password: str = "box-test-password") -> None:
    """Write ``/etc/silvasonic/gateway.env`` (0600 root:root) using Debian 13 Caddy."""
    hash_res = box.exec(["/usr/bin/caddy", "hash-password", "--plaintext", password], check=True)
    pw_hash = hash_res.stdout.strip().splitlines()[-1].strip()
    box.write_file(
        "/etc/silvasonic/gateway.env",
        f"SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH={pw_hash}\n",
        mode=0o600,
        owner="root:root",
    )


def test_defect_adr0056_f11_install_into_truly_empty_root(
    box_truly_empty_staged: tuple[StationBox, str, str],
    box_bundles: BoxBundles,
) -> None:
    """ADR-0056 P3 (R1, R2, R3, R6, R8, R9): bare root refusal -> install -> Recorder chain."""
    station_box, tar_a, cache = box_truly_empty_staged

    # R8: bare Debian 13 + Caddy without gateway.env (P4) refuses in one clear error
    # before creating any user, directory, host file, or lock.
    ref_rc, ref_doc, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert ref_rc == 3, ref_doc
    assert ref_doc.get("ok") is False
    assert "gateway.env" in str(ref_doc.get("error", ""))
    assert station_box.exec(["id", "silvasonic"], check=False).returncode != 0
    for absent in (
        "/var/lib/silvasonic",
        "/opt/silvasonic",
        "/etc/sysusers.d/silvasonic.conf",
        "/etc/tmpfiles.d/silvasonic.conf",
        "/run/silvasonic-install.lock",
    ):
        station_box.exec(["test", "!", "-e", absent], check=True)

    # R8 & R1: providing ONLY gateway.env lets install create UID/GID 450 and all directories
    # via sysusers.d and tmpfiles.d without hand-made user, directories, or station.env.
    _write_gateway_env(station_box)
    rc, doc, res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0 and doc.get("ok") is True, f"{res.stdout}\n{res.stderr}"
    assert doc.get("release_id") == box_bundles.release_a.release_id

    assert station_box.exec(["id", "-u", "silvasonic"], check=True).stdout.strip() == "450"
    assert station_box.exec(["id", "-g", "silvasonic"], check=True).stdout.strip() == "450"
    station_box.exec(["test", "!", "-e", "/etc/silvasonic/station.env"], check=True)
    station_box.exec(["test", "-f", "/etc/sysusers.d/silvasonic.conf"], check=True)
    station_box.exec(["test", "-f", "/etc/tmpfiles.d/silvasonic.conf"], check=True)

    for rel in (
        "",
        "/recorder",
        "/config",
        "/config/recorder",
        "/database",
        "/models",
        "/controller",
        "/processor",
        "/birdnet",
        "/bats",
    ):
        st = station_box.exec(
            ["stat", "-c", "%a %U:%G", f"/var/lib/silvasonic{rel}"], check=True
        ).stdout.strip()
        assert st == "755 silvasonic:silvasonic", (rel, st)
    nh_st = station_box.exec(
        ["stat", "-c", "%a %U:%G", "/var/lib/silvasonic/network-helper"], check=True
    ).stdout.strip()
    assert nh_st == "700 root:root", nh_st

    # R4: standard host carries no 10-silvasonic-station.conf drop-ins.
    dropins = station_box.exec(
        ["find", "/etc/systemd/system", "-name", "10-silvasonic-station.conf"], check=True
    ).stdout.strip()
    assert dropins == "", dropins

    _assert_accepted(station_box)

    # R2: RequiresMountsFor and dropped StateDirectory= verified through systemd itself.
    rec_unit_name = f"silvasonic-recorder@{_BOX_RECORDER_INSTANCE}.service"
    rec_mounts = station_box.unit_properties(rec_unit_name, ["RequiresMountsFor"]).get(
        "RequiresMountsFor", ""
    )
    assert "/var/lib/silvasonic" in rec_mounts.split(), rec_mounts
    assert "/etc/silvasonic" not in rec_mounts.split(), rec_mounts

    caddy_mounts = station_box.unit_properties("caddy.service", ["RequiresMountsFor"]).get(
        "RequiresMountsFor", ""
    )
    assert "/etc/silvasonic" in caddy_mounts.split(), caddy_mounts
    assert "/var/lib/silvasonic" not in caddy_mounts.split(), caddy_mounts

    api_mounts = station_box.unit_properties("silvasonic-api.service", ["RequiresMountsFor"]).get(
        "RequiresMountsFor", ""
    )
    assert {"/var/lib/silvasonic", "/etc/silvasonic"}.issubset(set(api_mounts.split())), api_mounts

    fleet_mounts = station_box.unit_properties(
        "silvasonic-fleet-agent.service", ["RequiresMountsFor"]
    ).get("RequiresMountsFor", "")
    assert "/etc/silvasonic" in fleet_mounts.split(), fleet_mounts
    assert "/var/lib/silvasonic" not in fleet_mounts.split(), fleet_mounts

    nh_state_dir = station_box.unit_properties(
        "silvasonic-network-helper.service", ["StateDirectory"]
    ).get("StateDirectory", "")
    assert nh_state_dir == "", nh_state_dir

    # R6 & R9: Recorder's critical chain names no unit added by ADR-0056 / Stage 2.
    rec_unit = station_box.install_standin_recorder(_BOX_RECORDER_INSTANCE)
    station_box.assert_standin_recording(
        _BOX_RECORDER_INSTANCE, expected_release_id=box_bundles.release_a.release_id
    )
    chain_res = station_box.exec(
        ["systemd-analyze", "critical-chain", "--no-pager", rec_unit], check=True
    )
    chain_out = chain_res.stdout
    assert rec_unit in chain_out, chain_out
    forbidden_chain_units = (
        "silvasonic.target",
        "silvasonic-database-recover.service",
        "silvasonic-database-migrate.service",
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-api.service",
        "silvasonic-birdnet.service",
        "silvasonic-bats.service",
        "silvasonic-fleet-agent.service",
        "silvasonic-network-helper.service",
        "caddy.service",
    )
    for forbidden in forbidden_chain_units:
        assert forbidden not in chain_out, (forbidden, chain_out)
    station_box.exec(["systemctl", "stop", rec_unit], check=True)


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

    _assert_accepted(station_box)

    # Rollback without explicit DB choice must refuse (exit 3, D5).
    ref_rc, ref_doc, _ = station_box.run_installer(["rollback"])
    assert ref_rc == 3, ref_doc
    assert ref_doc.get("requires_choice") is True

    # Rollback with --restore-database sets aside N+1 DB and restores schema-N backup.
    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb_rc == 0, f"schema rollback failed: {rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("ok") is True
    assert rb_doc.get("current") == box_bundles.release_a.release_id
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

    _assert_accepted(station_box)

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

    _assert_accepted(station_box)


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

    _assert_accepted(station_box)

    # Cross the real migration backwards: bare rollback must refuse, --restore-database succeeds.
    ref_rc, ref_doc, _ = station_box.run_installer(["rollback"])
    assert ref_rc == 3 and ref_doc.get("requires_choice") is True, ref_doc

    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb_rc == 0, f"real-schema rollback failed: {rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("ok") is True
    assert rb_doc.get("current") == box_bundles.release_prev.release_id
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

    _assert_accepted(station_box)


def _list_set_aside_dbs(box: StationBox) -> list[str]:
    """Return sorted main ``silvasonic.db.rollback-*`` files (excluding ``-wal``/``-shm``)."""
    res = box.exec(
        [
            "sh",
            "-eu",
            "-c",
            "ls -1 /var/lib/silvasonic/database/silvasonic.db.rollback-* 2>/dev/null "
            "| grep -vE -- '-(wal|shm)$' || true",
        ],
        check=True,
    )
    return sorted(line.strip() for line in res.stdout.splitlines() if line.strip())


def _git_show_tag_file(tag: str, rel_path: str) -> bytes:
    """Read ``rel_path`` from Git tag ``tag``; fail loudly (never skip) if missing (D2)."""
    proc = subprocess.run(
        ["git", "show", f"{tag}:{rel_path}"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        pytest.fail(
            f"git tag {tag!r} (or {rel_path} at that tag) is not available locally: {detail}. "
            f"Fetch it with: git fetch --depth=1 origin refs/tags/{tag}:refs/tags/{tag}"
        )
    return proc.stdout


def _git_show_native_tree(ref: str) -> dict[str, bytes]:
    """Read every file under ``deploy/native/`` at Git ``ref``; fail loudly if missing."""
    ls_proc = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", ref, "--", "deploy/native/"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if ls_proc.returncode != 0:
        detail = ls_proc.stderr.strip()
        pytest.fail(
            f"git ref {ref!r} is not available locally: {detail}. "
            f"Fetch it with: git fetch --depth=1 origin {ref}"
        )
    tree: dict[str, bytes] = {}
    for rel in sorted(line.strip() for line in ls_proc.stdout.splitlines() if line.strip()):
        show_proc = subprocess.run(
            ["git", "show", f"{ref}:{rel}"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        if show_proc.returncode != 0:
            detail = show_proc.stderr.decode("utf-8", errors="replace").strip()
            pytest.fail(
                f"git ref {ref!r} ({rel}) is not readable locally: {detail}. "
                f"Fetch it with: git fetch --depth=1 origin {ref}"
            )
        tree[rel] = show_proc.stdout
    return tree


def test_case_p2_transient_migration_records_set_aside_pruning_and_hold(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """ADR-0056 P2 (R1-R5, L5, L8): transient migrate, /var/lib records, pruning, and hold."""
    _, cache = _bootstrap_release_a(station_box, box_bundles)
    tar_schema = station_box.stage_tarball(
        box_bundles.release_b_schema.tarball_path, refresh_scripts=False
    )
    tar_bad = station_box.stage_tarball(
        box_bundles.release_b_failing.tarball_path, refresh_scripts=False
    )
    schema_n = box_bundles.release_a.min_schema_version

    # R5: /opt/silvasonic holds releases only; records live in 0700 /var/lib/silvasonic-install.
    opt_entries = sorted(
        station_box.exec(["ls", "-1A", "/opt/silvasonic"], check=True).stdout.split()
    )
    assert opt_entries == ["current", "releases"], opt_entries
    state_stat = station_box.exec(
        ["stat", "-c", "%a %U:%G", "/var/lib/silvasonic-install"], check=True
    ).stdout.strip()
    assert state_stat == "700 root:root", state_stat
    station_box.exec(
        ["test", "-f", "/var/lib/silvasonic-install/managed-host-files.json"], check=True
    )
    station_box.exec(
        ["test", "!", "-e", "/var/lib/silvasonic-install/switch-in-progress.json"], check=True
    )

    # R1 & L8: pre-switch migration runs in transient unit and journal names the release.
    up1_rc, up1_doc, up1_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up1_rc == 0, f"schema upgrade failed: {up1_res.stdout}\n{up1_res.stderr}"
    assert up1_doc.get("ok") is True
    assert _read_db_state(station_box)["user_version"] == schema_n + 1
    station_box.exec(["test", "!", "-e", "/opt/silvasonic/last-migration.json"], check=True)

    journal_raw = station_box.exec(
        ["cat", "/var/lib/silvasonic/database/migration-journal.json"], check=True
    ).stdout
    journal_doc = json.loads(journal_raw)
    mig_entries = [e for e in journal_doc["entries"] if e["kind"] == "migration"]
    assert mig_entries, journal_doc
    assert mig_entries[-1]["state"] == "applied"
    assert mig_entries[-1]["release"] == box_bundles.release_b_schema.release_id

    # R4: explicit rollback without flag names backup time and loss notice before any change.
    ref_rc, ref_doc, _ = station_box.run_installer(["rollback"])
    assert ref_rc == 3, ref_doc
    assert ref_doc.get("requires_choice") is True
    assert ref_doc.get("backup_timestamp")
    assert "Recordings are indexed again from their journals" in str(ref_doc.get("error", ""))

    # R3: rollback --restore-database uses recover chain -> set-aside #1 created.
    rb1_rc, rb1_doc, rb1_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb1_rc == 0, f"rollback #1 failed: {rb1_res.stdout}\n{rb1_res.stderr}"
    assert rb1_doc.get("current") == box_bundles.release_a.release_id
    assert rb1_doc.get("database_restored") is True
    assert _read_db_state(station_box)["user_version"] == schema_n
    assert len(_list_set_aside_dbs(station_box)) == 1
    _assert_accepted(station_box)

    # Second upgrade + rollback creates set-aside #2 so two set-aside files sit on disk.
    up2_rc, _, up2_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up2_rc == 0, f"schema upgrade #2 failed: {up2_res.stdout}\n{up2_res.stderr}"
    rb2_rc, _, rb2_res = station_box.run_installer(["rollback", "--restore-database"])
    assert rb2_rc == 0, f"rollback #2 failed: {rb2_res.stdout}\n{rb2_res.stderr}"
    set_asides_two = _list_set_aside_dbs(station_box)
    assert len(set_asides_two) == 2, set_asides_two

    # R2: rolled-back update must NOT prune set-aside databases.
    bad_rc, bad_doc, _ = station_box.run_installer(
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
    assert bad_rc == 5 and bad_doc.get("rolled_back") is True, bad_doc
    assert _list_set_aside_dbs(station_box) == set_asides_two

    # R2: verified update prunes older set-aside databases, leaving only the newest one.
    up3_rc, up3_doc, up3_res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_schema]
    )
    assert up3_rc == 0, f"schema upgrade #3 failed: {up3_res.stdout}\n{up3_res.stderr}"
    assert up3_doc.get("ok") is True
    assert len(_list_set_aside_dbs(station_box)) == 1
    _assert_accepted(station_box)

    # R3 & L5: rollback --keep-database sets hold=true; recover unit refuses with exit 12.
    keep_rc, keep_doc, keep_res = station_box.run_installer(["rollback", "--keep-database"])
    assert keep_rc == 0, f"rollback --keep-database failed: {keep_res.stdout}\n{keep_res.stderr}"
    assert keep_doc.get("current") == box_bundles.release_a.release_id
    assert keep_doc.get("database_restored") is False
    assert keep_doc.get("stage2_services_started") is False
    assert _read_db_state(station_box)["user_version"] == schema_n + 1

    set_asides_before_hold = _list_set_aside_dbs(station_box)
    rec_run = station_box.exec(
        ["systemctl", "restart", "silvasonic-database-recover.service"], check=False
    )
    assert rec_run.returncode != 0
    rec_props = station_box.unit_properties(
        "silvasonic-database-recover.service", ["Result", "ExecMainStatus"]
    )
    assert rec_props.get("ExecMainStatus") == "12", rec_props
    assert _read_db_state(station_box)["user_version"] == schema_n + 1
    assert _list_set_aside_dbs(station_box) == set_asides_before_hold


def test_case_p2_rollback_across_record_move_and_older_installer_update(
    station_box: StationBox, box_bundles: BoxBundles, tmp_path: Path
) -> None:
    """ADR-0056 §6.1/§6.2 row P2 (R6): rollback across move, real v0.9.5 update, re-upgrade."""
    station_box.prepare_empty_station_root()
    cache = station_box.stage_models_cache(box_bundles.models_cache)

    # Build two pre-P2 releases carrying the real v0.9.5 installer, acceptance script, and
    # migrate unit (without the P2 recover unit) from the Git tag (L3 / D2).
    legacy_files = {
        "deploy/native/install.py": _git_show_tag_file(
            LEGACY_PRE_P2_TAG, "deploy/native/install.py"
        ),
        "deploy/native/accept_station.py": _git_show_tag_file(
            LEGACY_PRE_P2_TAG, "deploy/native/accept_station.py"
        ),
        "deploy/native/stage2/systemd/silvasonic-database-migrate.service": _git_show_tag_file(
            LEGACY_PRE_P2_TAG,
            "deploy/native/stage2/systemd/silvasonic-database-migrate.service",
        ),
    }
    legacy_drops = frozenset(
        {
            "deploy/native/stage2/systemd/silvasonic-database-recover.service",
            "deploy/native/sysusers/silvasonic.conf",
        }
    )

    seed_commit = (
        box_bundles.release_prev.commit
        if box_bundles.release_prev is not None
        else box_bundles.release_b_schema.commit
    )
    commit_leg1 = derive_second_commit(seed_commit)
    commit_leg2 = derive_second_commit(commit_leg1)

    leg1_tb = repack_bundle(
        box_bundles.release_a.tarball_path,
        tmp_path / "legacy-1",
        new_commit=commit_leg1,
        modified_files=legacy_files,
        drop_files=legacy_drops,
    )
    leg1_info = read_bundle_info(leg1_tb)
    extra_rel = "deploy/native/stage2/journald/60-box-legacy-extra.conf"
    leg2_tb = repack_bundle(
        box_bundles.release_a.tarball_path,
        tmp_path / "legacy-2",
        new_commit=commit_leg2,
        modified_files=legacy_files,
        drop_files=legacy_drops,
        extra_files={extra_rel: (b"[Journal]\nRateLimitIntervalSec=30s\n", False, "config")},
    )
    leg2_info = read_bundle_info(leg2_tb)

    # Plant a foreign operator host file and a pre-existing Caddyfile (preserved across installs).
    foreign_path = "/etc/systemd/journald.conf.d/99-foreign-operator.conf"
    station_box.exec(["install", "-d", "-m", "0755", "/etc/systemd/journald.conf.d"], check=True)
    station_box.write_file(
        foreign_path, "[Journal]\n# foreign operator file\n", mode=0o644, owner="root:root"
    )
    station_box.exec(["install", "-d", "-m", "0755", "/etc/caddy"], check=True)
    station_box.write_file(
        "/etc/caddy/Caddyfile", "# pre-existing host caddyfile\n", mode=0o644, owner="root:root"
    )

    # 1. Stage legacy_1 first (D1) so its real v0.9.5 install.py runs init-env and installs
    #    legacy_1 -> records live under /opt/silvasonic/.
    tar_leg1 = station_box.stage_tarball(leg1_tb, refresh_scripts=True)
    station_box.init_station_env()
    rc1, doc1, res1 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_leg1]
    )
    assert rc1 == 0 and doc1.get("ok") is True, f"{res1.stdout}\n{res1.stderr}"
    station_box.exec(["test", "-f", "/opt/silvasonic/managed-host-files.json"], check=True)
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic-install"], check=True)

    # 2. Upgrade across the move to P2 release_b using the P2 installer.
    tar_p2 = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=True)
    rc2, doc2, res2 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p2]
    )
    assert rc2 == 0 and doc2.get("ok") is True, f"{res2.stdout}\n{res2.stderr}"
    station_box.exec(
        ["test", "-f", "/var/lib/silvasonic-install/managed-host-files.json"], check=True
    )
    station_box.exec(["test", "-f", "/etc/sysusers.d/silvasonic.conf"], check=True)
    station_box.exec(["test", "!", "-e", "/opt/silvasonic/managed-host-files.json"], check=True)
    station_box.exec(["test", "!", "-e", "/opt/silvasonic/preserved-host-files"], check=True)
    _assert_accepted(station_box)

    # 3. Roll back across the move to legacy_1 -> records return to /opt, nothing left in /var/lib.
    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback"])
    assert rb_rc == 0 and rb_doc.get("ok") is True, f"{rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("current") == leg1_info.release_id
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic-install"], check=True)
    station_box.exec(["test", "!", "-e", "/etc/sysusers.d/silvasonic.conf"], check=True)
    station_box.exec(["test", "-f", "/opt/silvasonic/managed-host-files.json"], check=True)
    station_box.exec(["test", "-d", "/opt/silvasonic/preserved-host-files"], check=True)
    station_box.exec(["test", "-f", foreign_path], check=True)
    _assert_accepted(station_box)

    # 4. Run legacy_1's own installer to install legacy_2 (adds 60-box-legacy-extra.conf).
    tar_leg2 = station_box.stage_tarball(leg2_tb, refresh_scripts=True)
    rc4, doc4, res4 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_leg2]
    )
    assert rc4 == 0 and doc4.get("ok") is True, f"{res4.stdout}\n{res4.stderr}"
    assert doc4.get("release_id") == leg2_info.release_id
    station_box.exec(
        ["test", "-f", "/etc/systemd/journald.conf.d/60-box-legacy-extra.conf"], check=True
    )
    station_box.exec(["test", "-f", foreign_path], check=True)
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic-install"], check=True)

    # 5. Upgrade across the move again to P2 release_b -> tracks & cleans legacy_2's added file,
    #    leaves foreign file untouched, and leaves /opt/silvasonic releases-only.
    tar_p2_again = station_box.stage_tarball(
        box_bundles.release_b.tarball_path, refresh_scripts=True
    )
    rc5, doc5, res5 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p2_again]
    )
    assert rc5 == 0 and doc5.get("ok") is True, f"{res5.stdout}\n{res5.stderr}"
    assert doc5.get("release_id") == box_bundles.release_b.release_id
    station_box.exec(
        ["test", "!", "-e", "/etc/systemd/journald.conf.d/60-box-legacy-extra.conf"], check=True
    )
    station_box.exec(["test", "-f", foreign_path], check=True)
    station_box.exec(["test", "!", "-e", "/opt/silvasonic/managed-host-files.json"], check=True)
    station_box.exec(
        ["test", "-f", "/var/lib/silvasonic-install/managed-host-files.json"], check=True
    )
    station_box.exec(["test", "-d", "/var/lib/silvasonic-install/preserved-host-files"], check=True)
    station_box.exec(["test", "-f", "/etc/sysusers.d/silvasonic.conf"], check=True)
    _assert_accepted(station_box)


def test_case_p3_operator_only_station_env_update_and_rollback(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """ADR-0056 P3 (R1, R3, R9): existing user & dir mode kept, operator-only station.env.

    Rolls back between two P3+ releases (a pre-P3 installer requires both path keys in
    ``station.env``; real pre-P3 rollback is proven by
    ``test_case_p3_rollback_to_pre_p3_and_old_installer_runs``).
    """
    station_box.prepare_empty_station_root()
    uid_before = station_box.exec(["id", "-u", "silvasonic"], check=True).stdout.strip()
    gid_before = station_box.exec(["id", "-g", "silvasonic"], check=True).stdout.strip()
    station_box.exec(["chmod", "0750", "/var/lib/silvasonic/recorder"], check=True)

    op_env = "SILVASONIC_API_WRITES_ENABLED=true\n"
    station_box.write_file(
        "/etc/silvasonic/station.env", op_env, mode=0o640, owner="root:silvasonic"
    )

    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    tar_b = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=False)
    cache = station_box.stage_models_cache(box_bundles.models_cache)

    rc_a, doc_a, res_a = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc_a == 0 and doc_a.get("ok") is True, f"{res_a.stdout}\n{res_a.stderr}"
    assert station_box.exec(["id", "-u", "silvasonic"], check=True).stdout.strip() == uid_before
    assert station_box.exec(["id", "-g", "silvasonic"], check=True).stdout.strip() == gid_before
    rec_st = station_box.exec(
        ["stat", "-c", "%a %U:%G", "/var/lib/silvasonic/recorder"], check=True
    ).stdout.strip()
    assert rec_st == "750 silvasonic:silvasonic", rec_st
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == op_env
    dropins = station_box.exec(
        ["find", "/etc/systemd/system", "-name", "10-silvasonic-station.conf"], check=True
    ).stdout.strip()
    assert dropins == "", dropins
    _assert_accepted(station_box)

    rc_b, doc_b, res_b = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_b]
    )
    assert rc_b == 0 and doc_b.get("ok") is True, f"{res_b.stdout}\n{res_b.stderr}"
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == op_env
    _assert_accepted(station_box)

    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback"])
    assert rb_rc == 0 and rb_doc.get("ok") is True, f"{rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("current") == box_bundles.release_a.release_id
    assert station_box.exec(["id", "-u", "silvasonic"], check=True).stdout.strip() == uid_before
    assert station_box.exec(["id", "-g", "silvasonic"], check=True).stdout.strip() == gid_before
    rec_st_after = station_box.exec(
        ["stat", "-c", "%a %U:%G", "/var/lib/silvasonic/recorder"], check=True
    ).stdout.strip()
    assert rec_st_after == "750 silvasonic:silvasonic", rec_st_after
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == op_env
    _assert_accepted(station_box)


def test_case_p3_deviating_station_env_restart_and_network_helper(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """ADR-0056 P3 (R2, R4, R9): deviating paths, network helper started, restart, no defaults."""
    alt_data = "/srv/silvasonic-alt"
    alt_run = "/run/silvasonic-alt"
    station_box.exec(
        [
            "useradd",
            "--system",
            "--home-dir",
            alt_data,
            "--no-create-home",
            "--shell",
            "/usr/sbin/nologin",
            "station_alt",
        ],
        check=True,
    )
    station_box.exec(
        ["install", "-d", "-m", "0755", "-o", "station_alt", "-g", "station_alt", alt_data],
        check=True,
    )
    _write_gateway_env(station_box)
    station_box.write_file(
        "/etc/silvasonic/station.env",
        f"SILVASONIC_DATA_ROOT={alt_data}\nSILVASONIC_RUNTIME_PATH={alt_run}\n",
        mode=0o640,
        owner="root:station_alt",
    )

    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    rc, doc, res = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc == 0 and doc.get("ok") is True, f"{res.stdout}\n{res.stderr}"

    # Deviating host gets 10-silvasonic-station.conf drop-ins and creates nothing under defaults.
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic"], check=True)
    station_box.exec(["test", "!", "-e", "/run/silvasonic"], check=True)
    nh_alt = station_box.exec(
        ["stat", "-c", "%a %U:%G", f"{alt_data}/network-helper"], check=True
    ).stdout.strip()
    assert nh_alt == "700 root:root", nh_alt
    api_dropin = station_box.exec(
        ["cat", "/etc/systemd/system/silvasonic-api.service.d/10-silvasonic-station.conf"],
        check=True,
    ).stdout
    assert f"RequiresMountsFor={alt_data}" in api_dropin, api_dropin

    # Start opt-in network helper via P4 marker; verify nothing created under /var/lib/silvasonic.
    nh_rc, nh_doc, nh_res = station_box.run_installer(["set-network-helper", "on"])
    assert nh_rc == 0 and nh_doc.get("ok") is True, f"{nh_res.stdout}\n{nh_res.stderr}"
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    station_box.exec(
        ["test", "-S", "/run/silvasonic-network-helper/network-helper.sock"], check=True
    )
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic"], check=True)
    station_box.exec(["test", "!", "-e", "/run/silvasonic"], check=True)
    _assert_accepted(station_box)

    # Restart container: tmpfiles.d recreates /run/silvasonic-alt, every unit + helper comes back,
    # and nothing is created under /var/lib/silvasonic or /run/silvasonic.
    station_box.hard_kill()
    station_box.start_again(boot_timeout=60.0)
    station_box.wait_for_unit("silvasonic.target", state="active", timeout=60.0)
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    station_box.exec(["test", "-d", alt_run], check=True)
    station_box.exec(["test", "!", "-e", "/var/lib/silvasonic"], check=True)
    station_box.exec(["test", "!", "-e", "/run/silvasonic"], check=True)
    _assert_accepted(station_box)


def test_case_p3_rollback_to_pre_p3_and_old_installer_runs(
    station_box: StationBox, box_bundles: BoxBundles, tmp_path: Path
) -> None:
    """ADR-0056 P3 (R5 / Review-1 M1): rollback to real 156a7291 predecessor & run its installer."""
    station_box.prepare_empty_station_root()
    cache = station_box.stage_models_cache(box_bundles.models_cache)

    pre_p3_files = _git_show_native_tree(LEGACY_PRE_P3_COMMIT)
    assert "deploy/native/sysusers/silvasonic.conf" not in pre_p3_files
    # The predecessor's tree as it was: P3 and P6b added two files and took one away.
    pre_p3_drops = frozenset(
        {
            "deploy/native/sysusers/silvasonic.conf",
            "deploy/native/stage2/systemd/silvasonic-memory-class.service",
        }
    )
    assert not pre_p3_drops & set(pre_p3_files)
    ram_dropin = "deploy/native/ram_dropin.py"
    pre_p3_extras = {ram_dropin: (pre_p3_files.pop(ram_dropin), True, "other")}

    seed_commit = (
        box_bundles.release_prev.commit
        if box_bundles.release_prev is not None
        else box_bundles.release_b_schema.commit
    )
    commit_pre1 = derive_second_commit(seed_commit)
    commit_pre2 = derive_second_commit(commit_pre1)

    pre1_tb = repack_bundle(
        box_bundles.release_a.tarball_path,
        tmp_path / "pre-p3-1",
        new_commit=commit_pre1,
        modified_files=pre_p3_files,
        drop_files=pre_p3_drops,
        extra_files=pre_p3_extras,
    )
    pre1_info = read_bundle_info(pre1_tb)
    extra_rel = "deploy/native/stage2/journald/60-box-pre-p3-extra.conf"
    pre2_tb = repack_bundle(
        box_bundles.release_a.tarball_path,
        tmp_path / "pre-p3-2",
        new_commit=commit_pre2,
        modified_files=pre_p3_files,
        drop_files=pre_p3_drops,
        extra_files={
            **pre_p3_extras,
            extra_rel: (b"[Journal]\nRateLimitIntervalSec=30s\n", False, "config"),
        },
    )
    pre2_info = read_bundle_info(pre2_tb)

    def assert_memory_limits_come_from(*, dropins: bool) -> None:
        """The predecessor writes two drop-ins into /etc; P6b sets the limits at boot instead."""
        found = station_box.exec(
            ["find", "/etc/systemd/system", "-name", "20-silvasonic-ram.conf"], check=True
        ).stdout.split()
        assert len(found) == (2 if dropins else 0), found
        unit = station_box.exec(
            ["test", "-e", "/etc/systemd/system/silvasonic-memory-class.service"], check=False
        )
        assert (unit.returncode == 0) is not dropins

    # Pre-P3 station has both path keys plus an operator key in station.env (preserved across P3).
    orig_env = (
        "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
        "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
        "SILVASONIC_API_WRITES_ENABLED=true\n"
    )
    station_box.write_file(
        "/etc/silvasonic/station.env", orig_env, mode=0o640, owner="root:silvasonic"
    )

    # 1. Install real pre-P3 release 1 with its own 156a7291 install.py.
    tar_pre1 = station_box.stage_tarball(pre1_tb, refresh_scripts=True)
    rc1, doc1, res1 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_pre1]
    )
    assert rc1 == 0 and doc1.get("ok") is True, f"{res1.stdout}\n{res1.stderr}"
    assert doc1.get("release_id") == pre1_info.release_id
    station_box.exec(["test", "!", "-e", "/etc/sysusers.d/silvasonic.conf"], check=True)
    assert_memory_limits_come_from(dropins=True)
    _assert_accepted(station_box)

    # 2. Upgrade to P3 release_b with HEAD's install.py.
    tar_p3 = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=True)
    rc2, doc2, res2 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p3]
    )
    assert rc2 == 0 and doc2.get("ok") is True, f"{res2.stdout}\n{res2.stderr}"
    station_box.exec(["test", "-f", "/etc/sysusers.d/silvasonic.conf"], check=True)
    dropins = station_box.exec(
        ["find", "/etc/systemd/system", "-name", "10-silvasonic-station.conf"], check=True
    ).stdout.strip()
    assert dropins == "", dropins
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == orig_env
    assert_memory_limits_come_from(dropins=False)
    _assert_accepted(station_box)

    # 3. Roll back to pre-P3 release 1 -> sysusers.d removed, real pre-P3 units restored, env kept.
    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback"])
    assert rb_rc == 0 and rb_doc.get("ok") is True, f"{rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("current") == pre1_info.release_id
    station_box.exec(["test", "!", "-e", "/etc/sysusers.d/silvasonic.conf"], check=True)
    mig_unit = station_box.exec(
        ["cat", "/etc/systemd/system/silvasonic-database-migrate.service"], check=True
    ).stdout
    assert "EnvironmentFile=/etc/silvasonic/station.env" in mig_unit, mig_unit
    nh_unit = station_box.exec(
        ["cat", "/etc/systemd/system/silvasonic-network-helper.service"], check=True
    ).stdout
    assert "StateDirectory=silvasonic/network-helper" in nh_unit, nh_unit
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == orig_env
    assert_memory_limits_come_from(dropins=True)
    _assert_accepted(station_box)

    # 4. Run the predecessor's OWN 156a7291 install.py to install pre-P3 release 2.
    tar_pre2 = station_box.stage_tarball(pre2_tb, refresh_scripts=True)
    rc4, doc4, res4 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_pre2]
    )
    assert rc4 == 0 and doc4.get("ok") is True, f"{res4.stdout}\n{res4.stderr}"
    assert doc4.get("release_id") == pre2_info.release_id
    station_box.exec(["test", "!", "-e", "/etc/sysusers.d/silvasonic.conf"], check=True)
    station_box.exec(
        ["test", "-f", "/etc/systemd/journald.conf.d/60-box-pre-p3-extra.conf"], check=True
    )
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == orig_env
    assert_memory_limits_come_from(dropins=True)
    _assert_accepted(station_box)

    # 5. Re-upgrade to P3 release_b -> sysusers.d returns, pre2's extra file cleaned, env kept.
    tar_p3_again = station_box.stage_tarball(
        box_bundles.release_b.tarball_path, refresh_scripts=True
    )
    rc5, doc5, res5 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p3_again]
    )
    assert rc5 == 0 and doc5.get("ok") is True, f"{res5.stdout}\n{res5.stderr}"
    assert doc5.get("release_id") == box_bundles.release_b.release_id
    station_box.exec(["test", "-f", "/etc/sysusers.d/silvasonic.conf"], check=True)
    station_box.exec(
        ["test", "!", "-e", "/etc/systemd/journald.conf.d/60-box-pre-p3-extra.conf"], check=True
    )
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == orig_env
    assert_memory_limits_come_from(dropins=False)
    _assert_accepted(station_box)


def _gateway_http_request(
    box: StationBox,
    *,
    method: str,
    path: str,
    user: str | None = None,
    password: str | None = None,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Perform an HTTP request against Caddy on loopback without exposing secrets in argv."""
    status, body, _headers = _gateway_http_request_with_headers(
        box,
        method=method,
        path=path,
        user=user,
        password=password,
        json_body=json_body,
        extra_headers=extra_headers,
    )
    return status, body


def _gateway_http_request_with_headers(
    box: StationBox,
    *,
    method: str,
    path: str,
    user: str | None = None,
    password: str | None = None,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    """Perform an HTTP request against Caddy and return ``(status, body, lower_headers)``."""
    py = (
        "import base64, json, sys, urllib.error, urllib.request\n"
        "payload = json.loads(sys.stdin.read())\n"
        "req = urllib.request.Request(\n"
        "    'http://127.0.0.1:80' + payload['path'], method=payload['method']\n"
        ")\n"
        "if payload.get('user') is not None:\n"
        "    raw = f\"{payload['user']}:{payload['password']}\".encode('utf-8')\n"
        "    req.add_header('Authorization', 'Basic ' + base64.b64encode(raw).decode('ascii'))\n"
        "for hk, hv in (payload.get('headers') or {}).items():\n"
        "    req.add_header(hk, hv)\n"
        "if payload.get('body') is not None:\n"
        "    req.add_header('Content-Type', 'application/json')\n"
        "    req.add_header('X-Silvasonic-Csrf', '1')\n"
        "    data = json.dumps(payload['body']).encode('utf-8')\n"
        "else:\n"
        "    data = None\n"
        "try:\n"
        "    with urllib.request.urlopen(req, data=data, timeout=10) as resp:\n"
        "        hdrs = {k.lower(): v for k, v in resp.headers.items()}\n"
        "        print(json.dumps({\n"
        "            'status': resp.status, 'body': resp.read().decode('utf-8'), 'headers': hdrs\n"
        "        }))\n"
        "except urllib.error.HTTPError as exc:\n"
        "    body = exc.read().decode('utf-8', 'replace')\n"
        "    hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}\n"
        "    print(json.dumps({'status': exc.code, 'body': body, 'headers': hdrs}))\n"
    )
    res = box.exec(
        ["python3", "-I", "-B", "-c", py],
        input_text=json.dumps(
            {
                "method": method,
                "path": path,
                "user": user,
                "password": password,
                "body": json_body,
                "headers": extra_headers or {},
            }
        ),
        check=True,
    )
    parsed = json.loads(res.stdout.strip())
    return int(parsed["status"]), str(parsed["body"]), dict(parsed.get("headers", {}))


def _gateway_patch_station(
    box: StationBox,
    *,
    user: str,
    password: str,
    name: str,
) -> tuple[int, str]:
    """Fetch current ``ETag`` via ``GET /api/v1/station`` and send ``PATCH /api/v1/station``."""
    st_get, body_get, hdrs = _gateway_http_request_with_headers(
        box, method="GET", path="/api/v1/station", user=user, password=password
    )
    assert st_get == 200, (st_get, body_get)
    etag = hdrs.get("etag")
    assert etag, f"GET /api/v1/station missing ETag header: {hdrs}"
    return _gateway_http_request(
        box,
        method="PATCH",
        path="/api/v1/station",
        user=user,
        password=password,
        json_body={"name": name},
        extra_headers={"If-Match": etag},
    )


def test_case_p4_fresh_station_from_bundle_alone(
    station_box: StationBox, box_bundles: BoxBundles
) -> None:
    """ADR-0056 P4 (R1, R2, R3, R5, R7): fresh empty root from bundle + identity commands alone."""
    tar_a = station_box.stage_tarball(box_bundles.release_a.tarball_path)
    cache = station_box.stage_models_cache(box_bundles.models_cache)

    gw_user = "station-op"
    gw_pw = "BoxFreshGatewayPass-42!"
    fleet_tok = "sft_BoxFreshFleetToken1234567890"

    # 1. Provision identity strictly via install.py commands (no prepare_empty_station_root).
    rc_id, doc_id, res_id = station_box.run_installer(["init-identity"])
    assert rc_id == 0 and doc_id.get("ok") is True, f"{res_id.stdout}\n{res_id.stderr}"
    station_id = str(doc_id["station_id"])

    rc_gw, doc_gw, res_gw = station_box.run_installer(
        ["set-gateway-login", "--user", gw_user, "--password-stdin"],
        input_text=f"{gw_pw}\n",
    )
    assert rc_gw == 0 and doc_gw.get("ok") is True, f"{res_gw.stdout}\n{res_gw.stderr}"

    rc_fl, doc_fl, res_fl = station_box.run_installer(
        [
            "set-fleet",
            "--url",
            "http://127.0.0.1:9999",
            "--allow-http",
            "--token-stdin",
        ],
        input_text=f"{fleet_tok}\n",
    )
    assert rc_fl == 0 and doc_fl.get("ok") is True, f"{res_fl.stdout}\n{res_fl.stderr}"

    # 2. Install release bundle onto the fresh root (no station.env, no pre-created user/dirs).
    rc_in, doc_in, res_in = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_a]
    )
    assert rc_in == 0 and doc_in.get("ok") is True, f"{res_in.stdout}\n{res_in.stderr}"

    # 3. Unauthenticated request returns 401; authenticated GET /api/v1/info works & writes off.
    st_unauth, _ = _gateway_http_request(station_box, method="GET", path="/api/v1/info")
    assert st_unauth == 401

    st_info, body_info = _gateway_http_request(
        station_box, method="GET", path="/api/v1/info", user=gw_user, password=gw_pw
    )
    assert st_info == 200, body_info
    info_doc = json.loads(body_info)
    assert info_doc.get("writes_enabled") is False, info_doc
    assert _read_db_state(station_box)["station_id"] == station_id

    st_patch, body_patch = _gateway_patch_station(
        station_box, user=gw_user, password=gw_pw, name="Fresh Renamed"
    )
    assert st_patch == 403 and "writes_disabled" in body_patch, (st_patch, body_patch)

    # 4. Fleet agent started with its LoadCredential fleet-token.
    fa_props = station_box.unit_properties("silvasonic-fleet-agent.service", ["ActiveState"])
    assert fa_props.get("ActiveState") == "active", fa_props
    station_box.exec(
        ["test", "-s", "/run/credentials/silvasonic-fleet-agent.service/fleet-token"],
        check=True,
    )

    # 5. Recreated database keeps the exact same station identifier from /etc/silvasonic/station-id.
    station_box.exec(["systemctl", "stop", "silvasonic.target"], check=True)
    station_box.exec(
        ["rm", "-f", _STATION_DB, f"{_STATION_DB}-wal", f"{_STATION_DB}-shm"], check=True
    )
    station_box.exec(["systemctl", "restart", "silvasonic-database-migrate.service"], check=True)
    station_box.exec(["systemctl", "start", "silvasonic.target"], check=True)
    station_box.wait_for_unit("silvasonic-controller.service", state="active", timeout=30.0)
    station_box.wait_for_unit("silvasonic-api.service", state="active", timeout=30.0)
    assert _read_db_state(station_box)["station_id"] == station_id

    # 6. Network helper skipped without marker; acceptance passes without and with marker.
    nh_off = station_box.unit_properties("silvasonic-network-helper.service", ["ActiveState"])
    assert nh_off.get("ActiveState") == "inactive", nh_off
    _assert_accepted(station_box)

    rc_nh_on, doc_nh_on, _ = station_box.run_installer(["set-network-helper", "on"])
    assert rc_nh_on == 0 and doc_nh_on.get("enabled") is True
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    _assert_accepted(station_box)

    rc_nh_off, doc_nh_off, _ = station_box.run_installer(["set-network-helper", "off"])
    assert rc_nh_off == 0 and doc_nh_off.get("enabled") is False
    station_box.wait_for_unit("silvasonic-network-helper.service", state="inactive", timeout=30.0)
    _assert_accepted(station_box)

    # 7. Operator-only station.env with SILVASONIC_API_WRITES_ENABLED=true enables PATCH.
    station_box.write_file(
        "/etc/silvasonic/station.env",
        "SILVASONIC_API_WRITES_ENABLED=true\n",
        mode=0o640,
        owner="root:silvasonic",
    )
    station_box.exec(["systemctl", "restart", "silvasonic-api.service"], check=True)
    station_box.wait_for_unit("silvasonic-api.service", state="active", timeout=30.0)
    st_patch_ok, body_patch_ok = _gateway_patch_station(
        station_box, user=gw_user, password=gw_pw, name="Operator Enabled"
    )
    assert st_patch_ok == 200, (st_patch_ok, body_patch_ok)
    _assert_accepted(station_box)

    # 8. R1/R3: no secrets leaked in installer outputs, status files, or systemd journal.
    enc_key = station_box.exec(
        ["cat", "/etc/silvasonic/credentials/encryption-key"], check=True
    ).stdout.strip()
    gw_text = station_box.exec(["cat", "/etc/silvasonic/gateway.env"], check=True).stdout
    gw_hash = next(
        line.split("=", 1)[1].strip()
        for line in gw_text.splitlines()
        if line.startswith("SILVASONIC_GATEWAY_PASSWORD_HASH=")
    )
    journal_text = station_box.exec(["journalctl", "--no-pager"], check=True).stdout
    status_dump = station_box.exec(
        ["sh", "-c", "cat /run/silvasonic/*/status.json 2>/dev/null || true"], check=True
    ).stdout
    combined = "\n".join(
        [
            res_id.stdout,
            res_id.stderr,
            res_gw.stdout,
            res_gw.stderr,
            res_fl.stdout,
            res_fl.stderr,
            res_in.stdout,
            res_in.stderr,
            journal_text,
            status_dump,
        ]
    )
    for secret in (gw_pw, gw_hash, enc_key, fleet_tok):
        assert secret not in combined


def _repack_pre_p4_bundle(box_bundles: BoxBundles, tmp_path: Path, name: str) -> tuple[Path, str]:
    """Repack ``release_a`` with the real pre-P4 ``deploy/native/`` tree from git (Review-1 M2)."""
    pre_p4_files = _git_show_native_tree(LEGACY_PRE_P4_COMMIT)
    assert "ConditionPathExists=/etc/silvasonic/network-helper.enabled" not in pre_p4_files[
        "deploy/native/stage2/systemd/silvasonic-network-helper.service"
    ].decode("utf-8")
    commit_pre = derive_second_commit(box_bundles.release_b.commit)
    tb = repack_bundle(
        box_bundles.release_a.tarball_path,
        tmp_path / name,
        new_commit=commit_pre,
        modified_files=pre_p4_files,
    )
    return tb, read_bundle_info(tb).release_id


def test_case_p4_upgrade_across_move_rollback_and_second_update(
    station_box: StationBox, box_bundles: BoxBundles, tmp_path: Path
) -> None:
    """ADR-0056 P4 (R4, R5, R7, M2): real pre-P4 predecessor, 4-key env, writes stay on, rb."""
    station_box.prepare_empty_station_root()
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    pre_tb, pre_id = _repack_pre_p4_bundle(box_bundles, tmp_path, "pre-p4-move")
    tar_pre = station_box.stage_tarball(pre_tb, refresh_scripts=True)

    four_key_env = (
        "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
        "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
        "SILVASONIC_API_WRITES_ENABLED=true\n"
        "SILVASONIC_ARCHIVE_BUDGET_BYTES=1073741824\n"
        "SILVASONIC_ARCHIVE_BUDGET_START=2026-01-01\n"
        "SILVASONIC_ARCHIVE_BUDGET_END=2026-12-31\n"
    )
    station_box.write_file(
        "/etc/silvasonic/station.env", four_key_env, mode=0o640, owner="root:silvasonic"
    )

    # 1. Install real pre-P4 release with its own installer and enable network-helper legacy link.
    rc1, doc1, res1 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_pre]
    )
    assert rc1 == 0 and doc1.get("ok") is True, f"{res1.stdout}\n{res1.stderr}"
    station_box.exec(
        ["systemctl", "enable", "--now", "silvasonic-network-helper.service"], check=True
    )
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    db_id_before = _read_db_state(station_box)["station_id"]
    _assert_accepted(station_box)

    legacy_link = "/etc/systemd/system/silvasonic.target.wants/silvasonic-network-helper.service"
    marker = "/etc/silvasonic/network-helper.enabled"
    station_box.exec(["test", "-L", legacy_link], check=True)
    station_box.exec(["test", "!", "-e", marker], check=True)

    # 2. Upgrade across the move to P4: 4 keys kept, writes stay on, station-id adopted, link moved.
    tar_p4 = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=True)
    rc2, doc2, res2 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p4]
    )
    assert rc2 == 0 and doc2.get("ok") is True, f"{res2.stdout}\n{res2.stderr}"
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == (
        four_key_env
    )
    assert station_box.exec(["cat", "/etc/silvasonic/station-id"], check=True).stdout.strip() == (
        db_id_before
    )
    station_box.exec(["test", "-f", marker], check=True)
    station_box.exec(["test", "!", "-L", legacy_link], check=True)
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    # Prove domain writes stayed on via an authenticated PATCH /api/v1/station (ADR-0056 §6.1, M2).
    st_patch, body_patch = _gateway_patch_station(
        station_box, user="admin", password="box-test-password", name="Upgraded With Writes On"
    )
    assert st_patch == 200, (st_patch, body_patch)
    _assert_accepted(station_box)

    # 3. Roll back to real pre-P4: legacy link is put back, marker removed, real pre-P4
    # accept_station.py passes on /opt/silvasonic/current.
    rb_rc, rb_doc, rb_res = station_box.run_installer(["rollback"])
    assert rb_rc == 0 and rb_doc.get("ok") is True, f"{rb_res.stdout}\n{rb_res.stderr}"
    assert rb_doc.get("current") == pre_id
    station_box.exec(["test", "-L", legacy_link], check=True)
    station_box.exec(["test", "!", "-e", marker], check=True)
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    assert station_box.exec(["cat", "/etc/silvasonic/station.env"], check=True).stdout == (
        four_key_env
    )
    _assert_accepted(station_box)

    # 4. Second update across the move to P4: link removed again, marker & helper active.
    rc4, doc4, res4 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p4]
    )
    assert rc4 == 0 and doc4.get("ok") is True, f"{res4.stdout}\n{res4.stderr}"
    station_box.exec(["test", "-f", marker], check=True)
    station_box.exec(["test", "!", "-L", legacy_link], check=True)
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    _assert_accepted(station_box)


def test_case_p4_failed_verification_rollback_keeps_helper_enabled(
    station_box: StationBox, box_bundles: BoxBundles, tmp_path: Path
) -> None:
    """ADR-0056 P4 (R4, R7): forced verification failure rolls back with legacy helper enabled."""
    station_box.prepare_empty_station_root()
    cache = station_box.stage_models_cache(box_bundles.models_cache)
    pre_tb, pre_id = _repack_pre_p4_bundle(box_bundles, tmp_path, "pre-p4-fail-rb")
    tar_pre = station_box.stage_tarball(pre_tb, refresh_scripts=True)

    rc1, doc1, res1 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_pre]
    )
    assert rc1 == 0 and doc1.get("ok") is True, f"{res1.stdout}\n{res1.stderr}"
    station_box.exec(
        ["systemctl", "enable", "--now", "silvasonic-network-helper.service"], check=True
    )
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)

    # Build a broken P4 tarball whose API service immediately exits 1 so verification fails.
    api_unit = (
        REPO_ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-api.service"
    ).read_text(encoding="utf-8")
    broken_api = api_unit.replace(
        "ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.api",
        "ExecStart=/bin/false",
    ).replace("Restart=on-failure", "Restart=no")
    bad_commit = derive_second_commit(derive_second_commit(box_bundles.release_b.commit))
    bad_tb = repack_bundle(
        box_bundles.release_b.tarball_path,
        tmp_path / "p4-broken",
        new_commit=bad_commit,
        modified_files={
            "deploy/native/stage2/systemd/silvasonic-api.service": broken_api.encode("utf-8")
        },
    )
    tar_bad = station_box.stage_tarball(bad_tb, refresh_scripts=True)

    rc2, doc2, _ = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_bad]
    )
    assert rc2 == 5, doc2
    assert doc2.get("rolled_back") is True
    assert doc2.get("rollback", {}).get("current") == pre_id

    # Legacy enablement link stayed in place and network-helper is still enabled & active.
    legacy_link = "/etc/systemd/system/silvasonic.target.wants/silvasonic-network-helper.service"
    station_box.exec(["test", "-L", legacy_link], check=True)
    station_box.wait_for_unit("silvasonic-network-helper.service", state="active", timeout=30.0)
    _assert_accepted(station_box)


def test_case_p4_watchdog_set_aside_and_rollback(
    station_box: StationBox,
    box_bundles: BoxBundles,
    tmp_path: Path,
) -> None:
    """ADR-0056 §6.1 P4 (R6): install sets legacy Wi-Fi watchdog aside; rollback restores timer."""
    station_box.prepare_empty_station_root()
    cache = station_box.stage_models_cache(box_bundles.models_cache)

    # 1. Install a pre-P4 Stage 2 release and plant the legacy Wi-Fi watchdog files + timer.
    pre_tb, pre_id = _repack_pre_p4_bundle(box_bundles, tmp_path, "pre-p4-wd")
    tar_pre = station_box.stage_tarball(pre_tb, refresh_scripts=True)
    rc1, doc1, res1 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_pre]
    )
    assert rc1 == 0 and doc1.get("ok") is True, f"{res1.stdout}\n{res1.stderr}"

    script_content = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
    service_content = (
        "[Unit]\n"
        "Description=Silvasonic Legacy Wi-Fi Watchdog\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/bin/python3 /usr/local/sbin/silvasonic-wifi-watchdog.py\n"
    )
    timer_content = (
        "[Unit]\n"
        "Description=Silvasonic Legacy Wi-Fi Watchdog Timer\n"
        "[Timer]\n"
        "OnBootSec=10min\n"
        "OnUnitActiveSec=10min\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    station_box.write_file(
        "/usr/local/sbin/silvasonic-wifi-watchdog.py", script_content, mode=0o755
    )
    station_box.write_file(
        "/etc/systemd/system/silvasonic-wifi-watchdog.service", service_content, mode=0o644
    )
    station_box.write_file(
        "/etc/systemd/system/silvasonic-wifi-watchdog.timer", timer_content, mode=0o644
    )
    station_box.exec(["systemctl", "daemon-reload"], check=True)
    station_box.exec(["systemctl", "enable", "--now", "silvasonic-wifi-watchdog.timer"], check=True)

    # 2. Update to P4: sets the three watchdog files aside and disables the timer.
    tar_p4 = station_box.stage_tarball(box_bundles.release_b.tarball_path, refresh_scripts=True)
    rc2, doc2, res2 = station_box.run_installer(
        ["install", "--offline-models", "--models-cache", cache, tar_p4]
    )
    assert rc2 == 0 and doc2.get("ok") is True, f"{res2.stdout}\n{res2.stderr}"
    assert doc2.get("wifi_watchdog_set_aside") is True, doc2
    for host_path in (
        "/usr/local/sbin/silvasonic-wifi-watchdog.py",
        "/etc/systemd/system/silvasonic-wifi-watchdog.service",
        "/etc/systemd/system/silvasonic-wifi-watchdog.timer",
    ):
        station_box.exec(["test", "!", "-e", host_path], check=True)
    timer_after_p4 = station_box.exec(
        ["systemctl", "is-enabled", "silvasonic-wifi-watchdog.timer"], check=False
    )
    assert timer_after_p4.returncode != 0
    _assert_accepted(station_box)

    # 3. Roll back to pre-P4: puts all three files back and leaves the timer enabled.
    rc3, doc3, res3 = station_box.run_installer(["rollback"])
    assert rc3 == 0 and doc3.get("ok") is True, f"{res3.stdout}\n{res3.stderr}"
    assert doc3.get("current") == pre_id
    assert doc3.get("wifi_watchdog_restored") is True, doc3
    assert (
        station_box.exec(["cat", "/usr/local/sbin/silvasonic-wifi-watchdog.py"], check=True).stdout
        == script_content
    )
    assert (
        station_box.exec(
            ["cat", "/etc/systemd/system/silvasonic-wifi-watchdog.service"], check=True
        ).stdout
        == service_content
    )
    assert (
        station_box.exec(
            ["cat", "/etc/systemd/system/silvasonic-wifi-watchdog.timer"], check=True
        ).stdout
        == timer_content
    )
    enabled_rb = station_box.exec(
        ["systemctl", "is-enabled", "silvasonic-wifi-watchdog.timer"], check=True
    )
    assert enabled_rb.stdout.strip() == "enabled"
    _assert_accepted(station_box)
