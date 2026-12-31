"""``write --usb`` asks before two media can carry one station identity (ADR-0057 §2.3).

An earlier write of the station broke off on another medium. The warning about that
medium must stand in a question the operator answers, also when the medium in the board
is blank and would otherwise need no second question.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (REPO_ROOT / "deploy" / "provision", REPO_ROOT / "deploy" / "layout"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from tests.unit.test_provision_mass_readers import _make_sparse  # noqa: E402
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _disk_for_usb_port,
    _make_usb_board,
    _setup_usb_series_env,
)

_CANDIDATES = (
    ("Alpha Box", "silvasonic-alpha-box"),
    ("Beta Box", "silvasonic-beta-box"),
)
_EARLIER_SERIAL = "EARLIER-MEDIUM"


def _break_off_earlier_write(batch: Path) -> None:
    """Leave the ledger as a write of the first station that died on another medium."""
    from _provision import ledger

    lp = ledger.ledger_path_for_batch(batch)
    reservation = ledger.reserve_station_for_write(lp, batch_id="usb-batch", candidates=_CANDIDATES)
    assert reservation is not None and reservation.name == "Alpha Box"
    ledger.record_write_started(
        lp,
        batch_id="usb-batch",
        station_id=reservation.station_id,
        name=reservation.name,
        host="silvasonic-alpha-box",
        bundle_release="x",
        bundle_sha256="0" * 64,
        medium=ledger.MediumRecord(model="M", size_bytes=1, serial=_EARLIER_SERIAL, gpt_guid=None),
        token_id=None,
        token_prefix=None,
        token_status=None,
        ssh_host_key_fingerprints=None,
    )
    ledger.release_station_reservation(lp, reservation.name)


def _write_usb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    answers: tuple[str, ...],
    station_name: str | None = None,
    before: Callable[[Path], None] | None = None,
    during_first_question: Callable[[Path], None] | None = None,
) -> tuple[Any, list[str]]:
    """Run ``write --usb`` onto a blank medium; return the result or error, and the questions."""
    from _provision import writer, writer_child

    built, cache, models, batch, helper, gadget = _setup_usb_series_env(
        tmp_path, monkeypatch, station_names=("Alpha Box", "Beta Box")
    )
    usb_root = tmp_path / "sys_usb"
    _make_usb_board(usb_root, "1-2.1", serial="10000000a1000001", devnum="4")
    disk = _disk_for_usb_port(
        _make_sparse(tmp_path / "sd.raw"), name="sdb", serial="S1", usb_port="1-2.1"
    )
    present: list[Any] = []
    questions: list[str] = []

    def _rpiboot(cmd: Any, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        present[:] = [disk]
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def _confirm(prompt: str) -> str:
        questions.append(prompt)
        if len(questions) == 1 and during_first_question is not None:
            during_first_question(batch)
        return answers[len(questions) - 1]

    def _child(plan: Path, **_kw: Any) -> Any:
        return writer_child.execute_write_plan(
            writer_child.load_write_plan(plan),
            facts_reader=lambda: list(present),
            _allow_sparse_file_for_tests=True,
        )

    if before is not None:
        before(batch)
    try:
        outcome: Any = writer.write_station(
            batch,
            station_name=station_name,
            rpiboot=True,
            bootloader_mode="never",
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            model_cache=models,
            secret_command=[str(helper)],
            facts_reader=lambda: list(present),
            rpiboot_runner=_rpiboot,
            confirm_fn=_confirm,
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            progress_fn=lambda _msg: None,
            _allow_sparse_file_for_tests=True,
        )
    except writer.WriteAbortedError as exc:
        outcome = exc
    return outcome, questions


class TestEarlierMediumStandsInAQuestion:
    """The warning about the earlier medium is answered, not only printed."""

    def test_blank_medium_without_an_earlier_write_needs_one_question(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: nothing broke off before, so the one question is enough."""
        outcome, questions = _write_usb(tmp_path, monkeypatch, answers=("y",))
        assert outcome.station_name == "Alpha Box"
        assert len(questions) == 1

    def test_retry_onto_another_medium_names_the_earlier_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank medium in place of the interrupted one gets a second question."""
        outcome, questions = _write_usb(
            tmp_path, monkeypatch, answers=("y", "y"), before=_break_off_earlier_write
        )
        assert outcome.station_name == "Alpha Box"
        assert len(questions) == 2
        assert _EARLIER_SERIAL in questions[1]

    def test_declining_leaves_the_medium_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A "no" to that question writes no byte."""
        from _provision import writer

        outcome, questions = _write_usb(
            tmp_path, monkeypatch, answers=("y", "n"), before=_break_off_earlier_write
        )
        assert isinstance(outcome, writer.WriteAbortedError)
        assert len(questions) == 2
        with (tmp_path / "sd.raw").open("rb") as fh:
            assert not any(fh.read(16 * 1024 * 1024))

    @pytest.mark.parametrize("station_name", [None, "Alpha Box"])
    def test_write_that_breaks_off_during_the_question_is_asked_about(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, station_name: str | None
    ) -> None:
        """Another process's write of this station died while the first question stood."""
        outcome, questions = _write_usb(
            tmp_path,
            monkeypatch,
            answers=("y", "y"),
            station_name=station_name,
            during_first_question=_break_off_earlier_write,
        )
        assert outcome.station_name == "Alpha Box"
        assert len(questions) == 2
        assert _EARLIER_SERIAL in questions[1]


class TestFileSystemWrittenStraightToTheDisk:
    """D3: a disk that carries a file system without a partition table is not blank."""

    @pytest.mark.parametrize("fstype", ["f2fs", "swap"])
    def test_reported_file_system_is_refused_although_the_probe_reads_zeros(
        self, tmp_path: Path, fstype: str
    ) -> None:
        """``lsblk`` names it; the few places the probe reads are empty."""
        import dataclasses

        from _provision import disks

        img = _make_sparse(tmp_path / "card.raw")
        blank = _disk_for_usb_port(img, name="sdb", serial="S1", usb_port="1-2.1")
        station_probe = disks.probe_existing_station_data(img)
        assert disks.probe_blank_or_factory_formatted(img, blank, station_probe).is_eligible

        with_fs = dataclasses.replace(blank, fstype=fstype)
        assert not disks.probe_blank_or_factory_formatted(img, with_fs, station_probe).is_eligible
