"""Series provisioning orchestration: ``write-many``, ``bootloader``, and ``labels`` (mass1).

Standard library only (Python 3.12+). Reuses ``writer.write_station`` for every
station (no second writer, D1), ``bootloader`` for USB-C bootloader updates and
the shared workstation record (D3a), ``disks`` for D3 blank/factory-formatted
checks and ``/dev/disk/by-path`` reader identity (R1), ``ledger`` for locked
station claims and label export (R2, R6), and ``lifecycle`` for batch first-boot
following (R0).
"""

from __future__ import annotations

import atexit
import contextlib
import csv
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO

from _provision import (
    DEFAULT_KEYRING_PATH,
    DEFAULT_PERSISTENCE_TSV,
    batch,
    bootloader,
    bundle_cache,
    disks,
    fleet_client,
    ledger,
    lifecycle,
    poll,
    staging,
    writer,
    writer_child,
)
from _provision.secrets import (
    GatewayLoginSecret,
    SecretLeakError,
    SecretRedactor,
    SecretResolver,
    WifiSecret,
    run_clean_subprocess,
    sanitize_terminal_text,
    shield_helper_subprocesses_from_sigint,
)

SeriesSource = Literal["usb", "readers"]

#: What the operator does with a medium whose write broke off after it began.
_IDENTITY_MEDIUM_REMEDY = (
    "must be wiped or destroyed, or written again with 'provision.py write', before reuse"
)

#: Default parallel workers in ``write-many`` and ``bootloader`` (mass1 R2).
DEFAULT_PARALLEL: int = 4

#: Default sudo timestamp refresh interval in seconds (mass1 R3).
DEFAULT_SUDO_REFRESH_INTERVAL_S: float = 60.0

#: Default maximum wall time for a single series command on the injected clock (mass1 R12).
DEFAULT_SERIES_MAX_WAIT_S: float = 24.0 * 3600.0

#: Maximum time allowed for a single privileged disk inspection in series mode (M-C).
DEFAULT_INSPECT_TIMEOUT_S: float = 120.0


class SeriesError(RuntimeError):
    """Base error for ``write-many``, ``bootloader``, and ``labels`` operations."""


class SeriesAbortedError(SeriesError):
    """Raised when the operator declines the initial series confirmation."""


# ── R3: Sudo session manager (ask once, keepalive, exclusive re-auth) ────────


class SudoSession:
    """Manage ``sudo`` timestamp without ever reading or storing a password (mass1 R3).

    - ``authenticate()`` runs ``sudo -v`` directly on the operator's terminal.
    - A background keepalive periodically runs ``sudo -n -v`` to keep sudo's
      own timestamp fresh while the series runs.
    - When ``sudo -n -v`` (or a worker's ``sudo -n``) signals that a password
      is required again, ``reauth_needed`` is raised so the coordinator stops
      starting new media, waits for running media to finish, and then calls
      ``reauthenticate()`` alone at the terminal.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        refresh_interval_s: float = DEFAULT_SUDO_REFRESH_INTERVAL_S,
        validate_fn: Callable[[], bool] | None = None,
        refresh_fn: Callable[[], bool] | None = None,
    ) -> None:
        """Configure interactive validator and non-interactive keepalive refresher."""
        self.enabled = enabled
        self.refresh_interval_s = max(0.01, float(refresh_interval_s))
        self._validate_fn = validate_fn if validate_fn is not None else self._default_validate
        self._refresh_fn = refresh_fn if refresh_fn is not None else self._default_refresh
        self._lock = threading.Lock()
        self._reauth_needed = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _default_validate() -> bool:
        try:
            proc = subprocess.run(["sudo", "-v"], check=False)
            return proc.returncode == 0
        except OSError:
            return False

    @staticmethod
    def _default_refresh() -> bool:
        try:
            proc = run_clean_subprocess(["sudo", "-n", "-v"], timeout=15.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    @property
    def reauth_needed(self) -> bool:
        """Return True when sudo requires interactive re-authentication."""
        with self._lock:
            return self._reauth_needed

    def mark_reauth_needed(self) -> None:
        """Signal that a worker or keepalive saw sudo ask for authentication again."""
        if not self.enabled:
            return
        with self._lock:
            self._reauth_needed = True

    def authenticate(self) -> bool:
        """Ask for sudo authentication once at the terminal (no password stored)."""
        if not self.enabled:
            return True
        ok = bool(self._validate_fn())
        with self._lock:
            self._reauth_needed = not ok
        return ok

    def reauthenticate(self) -> bool:
        """Re-authenticate at the terminal once all running media have finished."""
        return self.authenticate()

    def refresh_once(self) -> bool:
        """Run one non-interactive ``sudo -n -v`` timestamp refresh."""
        if not self.enabled:
            return True
        ok = bool(self._refresh_fn())
        if not ok:
            self.mark_reauth_needed()
        return ok

    def start_keepalive(self) -> None:
        """Start the background ``sudo -n -v`` timestamp refresh thread."""
        if not self.enabled or self._thread is not None:
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.wait(self.refresh_interval_s):
                if self.reauth_needed:
                    continue
                self.refresh_once()

        self._thread = threading.Thread(target=_loop, name="silvasonic-sudo-keepalive", daemon=True)
        self._thread.start()

    def stop_keepalive(self) -> None:
        """Stop the background keepalive thread cleanly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ── R6: Labels CSV export ────────────────────────────────────────────────────


def _validate_labels_out_path(out_path: Path) -> None:
    """Verify *out_path* is a usable regular-file destination before starting (L-A)."""
    if out_path.is_symlink():
        raise SeriesError(f"refusing symlink labels destination: {out_path}")
    if out_path.exists() and not out_path.is_file():
        raise SeriesError(f"labels destination is not a regular file: {out_path}")

    # Check the target parent directory (or nearest existing ancestor if parent will be created).
    parent = out_path.parent
    check_dir = parent
    while not check_dir.exists() and check_dir != check_dir.parent:
        check_dir = check_dir.parent
    if not check_dir.is_dir():
        raise SeriesError(f"labels parent path is not a directory: {check_dir}")
    probe = check_dir / f".silvasonic-labels-probe.{os.getpid()}.{threading.get_ident()}"
    try:
        fd = os.open(
            probe,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        os.close(fd)
    except OSError as exc:
        raise SeriesError(
            f"labels destination directory {check_dir} is not writable: {exc}"
        ) from exc
    finally:
        with contextlib.suppress(OSError):
            probe.unlink(missing_ok=True)


def _read_disks_with_retry(
    facts_reader: disks.DiskFactsReader,
    *,
    sleep_fn: Callable[[float], None],
    max_attempts: int = 3,
) -> list[disks.DiskInfo]:
    """Read disks with bounded retry on transient ``DiskError`` (F3)."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return list(facts_reader())
        except disks.DiskError as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                sleep_fn(0.1)
    assert last_exc is not None
    raise last_exc


def _is_removable_reader_candidate(disk: disks.DiskInfo) -> bool:
    """Return True iff *disk* is a removable USB/MMC medium (F6: excludes internal data disks)."""
    is_usb_or_mmc = disk.tran in disks.ALLOWED_REMOVABLE_TRANSPORTS or disk.name.startswith(
        "mmcblk"
    )
    return bool(disk.removable and is_usb_or_mmc)


def _snapshot_reader_baseline(
    facts_reader: disks.DiskFactsReader,
    *,
    sleep_fn: Callable[[float], None],
    max_attempts: int = 3,
) -> list[disks.DiskInfo]:
    """Read reader baseline disks with bounded retry, failing closed on error (M-A)."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return list(facts_reader())
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                sleep_fn(0.1)
    raise SeriesError(f"cannot read initial disk list before starting series: {last_exc}")


def write_labels_csv(
    batch_path: Path,
    out_path: Path,
    *,
    redactor: SecretRedactor | None = None,
) -> list[ledger.StationLabelRow]:
    """Write ``name,host,group,short_id,written_at`` CSV of all written stations (R6).

    Atomic write with ``O_NOFOLLOW``; refuses symlink targets and any secret
    material. Never includes passwords, hashes, keys, or tokens.
    """
    active_redactor = redactor if redactor is not None else SecretRedactor()
    spec, issues = batch.parse_and_validate_batch(batch_path, require_external_files=False)
    if spec is None or issues:
        formatted = "; ".join(active_redactor.redact(i.format_line(batch_path)) for i in issues)
        raise SeriesError(f"invalid batch file: {formatted}")

    lp = ledger.ledger_path_for_batch(batch_path)
    rows = ledger.collect_written_station_labels(
        lp,
        batch_id=spec.batch_id,
        group=spec.group,
        batch_stations=[(st.name, st.host) for st in spec.stations],
    )

    buf = io.StringIO()
    csv_writer = csv.writer(buf, lineterminator="\n")
    csv_writer.writerow(["name", "host", "group", "short_id", "written_at"])
    for row in rows:
        csv_writer.writerow([row.name, row.host, row.group, row.short_id, row.written_at])
    csv_text = buf.getvalue()

    cause = active_redactor.explain_match(csv_text)
    if cause is not None:
        raise SecretLeakError(f"refusing to write secret material into labels CSV ({cause})")

    if out_path.is_symlink():
        raise SeriesError(f"refusing symlink labels destination: {out_path}")
    if out_path.exists() and not out_path.is_file():
        raise SeriesError(f"labels destination is not a regular file: {out_path}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    payload = csv_text.encode("utf-8")
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
        )
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, out_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise SeriesError(f"cannot write labels CSV {out_path}: {exc}") from exc
    return rows


# ── R5: Series result records & live/plain/JSON display ──────────────────────


@dataclass(frozen=True)
class SeriesWrittenRecord:
    """One successfully written station in a ``write-many`` run."""

    slot: str
    reader_id: str
    station_name: str
    station_id: str
    host: str
    way: ledger.ProvisionWay
    seconds: float
    total_bytes: int
    mb_per_s: float
    board_serial_suffix: str | None = None
    token_status: str | None = None
    token_pending_reason: str | None = None
    token_may_exist_on_server: bool = False

    @property
    def short_id(self) -> str:
        """Last six characters of ``station_id``."""
        return self.station_id[-6:]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secrets)."""
        out: dict[str, Any] = {
            "slot": self.slot,
            "reader_id": self.reader_id,
            "station": self.station_name,
            "station_id": self.station_id,
            "short_id": self.short_id,
            "host": self.host,
            "way": self.way,
            "seconds": round(self.seconds, 3),
            "total_bytes": self.total_bytes,
            "mb_per_s": round(self.mb_per_s, 2),
        }
        if self.board_serial_suffix is not None:
            out["board_serial_suffix"] = self.board_serial_suffix
        if self.token_status is not None:
            out["token_status"] = self.token_status
        if self.token_pending_reason is not None:
            out["token_pending_reason"] = self.token_pending_reason
        if self.token_may_exist_on_server:
            out["token_may_exist_on_server"] = True
        return out


@dataclass(frozen=True)
class SeriesFailedRecord:
    """One failed medium attempt in a ``write-many`` run."""

    slot: str
    reader_id: str
    station_name: str | None
    reason: str
    may_carry_identity: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        out: dict[str, Any] = {
            "slot": self.slot,
            "reader_id": self.reader_id,
            "station": self.station_name,
            "reason": self.reason,
        }
        if self.may_carry_identity:
            out["may_carry_identity"] = True
        return out


@dataclass(frozen=True)
class SeriesRejectedRecord:
    """One untouched medium rejected under D3 in a ``write-many`` run."""

    slot: str
    reader_id: str
    device_path: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "slot": self.slot,
            "reader_id": self.reader_id,
            "device": self.device_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SeriesWriteResult:
    """Complete result of a ``provision.py write-many`` run (R5)."""

    batch_id: str
    source: SeriesSource
    written: tuple[SeriesWrittenRecord, ...]
    failed: tuple[SeriesFailedRecord, ...]
    rejected: tuple[SeriesRejectedRecord, ...]
    left_over: tuple[str, ...]
    elapsed_seconds: float
    avg_seconds_per_card: float | None
    cards_per_hour: float
    mb_per_s_by_reader: Mapping[str, float]
    interrupted: bool
    exit_code: int
    labels_path: str | None = None
    follow_result: lifecycle.BatchFollowResult | None = None
    deadline_reached: bool = False
    held_by_other: tuple[str, ...] = ()
    batch_path: str | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        """Serialize the end summary event for ``--json`` (R5)."""
        pending_enrol = [w.station_name for w in self.written if w.token_status == "pending"]
        out: dict[str, Any] = {
            "event": "summary",
            "batch_id": self.batch_id,
            "source": self.source,
            "written": [w.to_dict() for w in self.written],
            "failed": [f.to_dict() for f in self.failed],
            "rejected": [r.to_dict() for r in self.rejected],
            "left_over": list(self.left_over),
            "held_by_other": list(self.held_by_other),
            "pending_enrol": pending_enrol,
            "interrupted": self.interrupted,
            "exit_code": self.exit_code,
            "stats": {
                "written_count": len(self.written),
                "failed_count": len(self.failed),
                "rejected_count": len(self.rejected),
                "left_over_count": len(self.left_over),
                "held_by_other_count": len(self.held_by_other),
                "pending_enrol_count": len(pending_enrol),
                "elapsed_seconds": round(self.elapsed_seconds, 3),
                "avg_seconds_per_card": (
                    round(self.avg_seconds_per_card, 2)
                    if self.avg_seconds_per_card is not None
                    else None
                ),
                "cards_per_hour": round(self.cards_per_hour, 2),
                "mb_per_s_by_reader": {
                    k: round(v, 2) for k, v in sorted(self.mb_per_s_by_reader.items())
                },
            },
        }
        if self.deadline_reached:
            out["deadline_reached"] = True
        if self.labels_path is not None:
            out["labels_path"] = self.labels_path
        if self.follow_result is not None:
            out["follow"] = self.follow_result.to_dict()
        return out

    def to_dict(self) -> dict[str, Any]:
        """Alias of :meth:`to_summary_dict` for API consistency."""
        return self.to_summary_dict()


def prompt_stderr(prompt: str) -> str:
    """Write *prompt* to stderr and read one line from stdin (L4: keeps ``--json`` stdout pure)."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if line == "":
        raise EOFError("EOF when reading confirmation")
    return line.rstrip("\r\n")


def _truncate_tty_line(line: str, width: int) -> str:
    """Fit a single TTY line within *width* columns so live redraws never wrap (L3)."""
    if width < 1 or len(line) <= width:
        return line
    if width == 1:
        return "…"
    return line[: width - 1] + "…"


@dataclass
class _SlotDisplayState:
    slot: str
    station: str
    step: str
    percent: int | None
    detail: str = ""


class SeriesDisplay:
    """Thread-safe TTY / plain-line / NDJSON status display for series runs (R5)."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        json_mode: bool = False,
        is_tty: bool | None = None,
        redactor: SecretRedactor | None = None,
        columns: int | None = None,
    ) -> None:
        """Initialize display mode (JSON, interactive TTY, or plain lines)."""
        self._stream: TextIO = stream if stream is not None else sys.stdout
        self.json_mode = json_mode
        if is_tty is None:
            try:
                self.is_tty = bool(self._stream.isatty()) and not json_mode
            except OSError:
                self.is_tty = False
        else:
            self.is_tty = bool(is_tty) and not json_mode
        self._redactor = redactor if redactor is not None else SecretRedactor()
        self._columns = columns
        self._lock = threading.Lock()
        self._slots: dict[str, _SlotDisplayState] = {}
        self._slot_order: list[str] = []
        self._drawn_lines = 0
        self._paused = False

    def _clean(self, text: str) -> str:
        return sanitize_terminal_text(self._redactor.redact(text))

    def _write_json(self, payload: Mapping[str, Any]) -> None:
        line = self._redactor.redact(json.dumps(dict(payload), sort_keys=True))
        self._stream.write(line + "\n")
        self._stream.flush()

    def _format_slot_line(self, st: _SlotDisplayState) -> str:
        pct = f"{st.percent:3d}%" if st.percent is not None else "  - "
        base = f"{st.slot:<10}  {st.station:<16}  {st.step:<11}  {pct}"
        if st.detail:
            return f"{base}  {st.detail}"
        return base

    def _redraw_tty_locked(self) -> None:
        if self._paused or not self.is_tty:
            return
        if self._drawn_lines > 0:
            self._stream.write(f"\x1b[{self._drawn_lines}A\r\x1b[J")
        width = (
            self._columns
            if self._columns is not None
            else shutil.get_terminal_size(fallback=(80, 24)).columns
        )
        lines = [
            _truncate_tty_line(self._format_slot_line(self._slots[k]), width)
            for k in self._slot_order
        ]
        if lines:
            self._stream.write("\n".join(lines) + "\n")
            self._stream.flush()
        self._drawn_lines = len(lines)

    def pause_for_prompt(self) -> None:
        """Finalize current TTY block so an exclusive terminal prompt can run cleanly (R3)."""
        with self._lock:
            self._paused = True
            self._drawn_lines = 0
            self._stream.flush()

    def resume_after_prompt(self) -> None:
        """Resume live rendering after an exclusive terminal prompt finishes."""
        with self._lock:
            self._paused = False
            self._redraw_tty_locked()

    def emit_event(self, payload: Mapping[str, Any], *, plain_message: str | None = None) -> None:
        """Emit a non-slot event (start, interrupt, sudo_reauth, notice)."""
        with self._lock:
            if self.json_mode:
                self._write_json(payload)
                return
            if plain_message:
                clean_msg = self._clean(plain_message)
                if self.is_tty and self._drawn_lines > 0:
                    self._stream.write(f"\x1b[{self._drawn_lines}A\r\x1b[J")
                    self._drawn_lines = 0
                self._stream.write(clean_msg + "\n")
                self._stream.flush()
                if self.is_tty and not self._paused:
                    self._redraw_tty_locked()

    def update_slot(
        self,
        *,
        slot: str,
        reader_id: str,
        station: str,
        step: str,
        percent: int | None,
        detail: str = "",
        event_kind: str = "progress",
        extra_json: Mapping[str, Any] | None = None,
    ) -> None:
        """Update one port/reader status line and emit its JSON or plain-line event."""
        clean_slot = self._clean(slot)
        clean_station = self._clean(station)
        clean_step = self._clean(step)
        clean_detail = self._clean(detail)
        with self._lock:
            if self.json_mode:
                ev: dict[str, Any] = {
                    "event": event_kind,
                    "slot": clean_slot,
                    "reader_id": self._clean(reader_id),
                    "station": clean_station if clean_station != "-" else None,
                    "step": clean_step,
                    "percent": percent,
                }
                if clean_detail:
                    ev["message"] = clean_detail
                if extra_json is not None:
                    ev.update(extra_json)
                self._write_json(ev)
                return

            if clean_slot not in self._slots:
                self._slot_order.append(clean_slot)
            st = _SlotDisplayState(
                slot=clean_slot,
                station=clean_station,
                step=clean_step,
                percent=percent,
                detail=clean_detail,
            )
            self._slots[clean_slot] = st
            if self.is_tty:
                self._redraw_tty_locked()
            else:
                self._stream.write(self._format_slot_line(st) + "\n")
                self._stream.flush()

    def emit_summary(self, result: SeriesWriteResult) -> None:
        """Render the final series summary table (or JSON summary event, R5)."""
        with self._lock:
            if self.json_mode:
                self._write_json(result.to_summary_dict())
                return
            self._drawn_lines = 0
            text = format_series_summary_table(result)
            self._stream.write("\n" + self._redactor.redact(text) + "\n")
            self._stream.flush()


def format_series_summary_table(result: SeriesWriteResult) -> str:
    """Format the R5 end-of-series table (written, failed, left over, speeds, throughput)."""
    clean_batch_id = sanitize_terminal_text(result.batch_id)
    lines: list[str] = [f"Series summary ({clean_batch_id}, source={result.source}):"]
    lines.append("")

    # Written table
    lines.append(f"Written ({len(result.written)}):")
    if result.written:
        has_token_col = any(rec.token_status is not None for rec in result.written)
        if has_token_col:
            lines.append(
                "  SLOT          STATION                   ID       TIME     MB/s    TOKEN"
            )
            lines.append(
                "  ------------  ------------------------  -------  -------  ------  --------------"
            )
        else:
            lines.append("  SLOT          STATION                   ID       TIME     MB/s")
            lines.append("  ------------  ------------------------  -------  -------  ------")
        for rec in result.written:
            clean_slot = sanitize_terminal_text(rec.slot)
            clean_station = sanitize_terminal_text(rec.station_name)
            clean_short = sanitize_terminal_text(rec.short_id)
            row = (
                f"  {clean_slot:<12}  {clean_station:<24}  …{clean_short:<6}  "
                f"{rec.seconds:6.1f}s  {rec.mb_per_s:6.1f}"
            )
            if has_token_col:
                if rec.token_status == "pending":
                    reason_lbl = (
                        f" ({sanitize_terminal_text(rec.token_pending_reason)})"
                        if rec.token_pending_reason
                        else ""
                    )
                    tok_lbl = f"pending{reason_lbl}"
                elif rec.token_status is not None:
                    tok_lbl = sanitize_terminal_text(rec.token_status)
                else:
                    tok_lbl = "-"
                row = f"{row}  {tok_lbl}"
            lines.append(row)
    else:
        lines.append("  (none)")

    # Failed table
    lines.append("")
    lines.append(f"Failed ({len(result.failed)}):")
    if result.failed:
        lines.append("  SLOT          STATION                   REASON")
        lines.append("  ------------  ------------------------  ------------------------------")
        for fail in result.failed:
            clean_slot = sanitize_terminal_text(fail.slot)
            st_lbl = sanitize_terminal_text(fail.station_name or "-")
            clean_reason = sanitize_terminal_text(fail.reason)
            lines.append(f"  {clean_slot:<12}  {st_lbl:<24}  {clean_reason}")
        identity_risks = [f for f in result.failed if f.may_carry_identity]
        for fail in identity_risks:
            clean_slot = sanitize_terminal_text(fail.slot)
            st_lbl = sanitize_terminal_text(fail.station_name or "-")
            lines.append(
                f"  WARNING: {clean_slot} ({st_lbl}) failed after writing began — that medium "
                f"may carry this station's identity and {_IDENTITY_MEDIUM_REMEDY}."
            )
    else:
        lines.append("  (none)")

    # Rejected (untouched) media if any
    if result.rejected:
        lines.append("")
        lines.append(f"Left untouched (not eligible under D3, {len(result.rejected)}):")
        for rej in result.rejected:
            clean_slot = sanitize_terminal_text(rej.slot)
            clean_dev = sanitize_terminal_text(rej.device_path)
            clean_reason = sanitize_terminal_text(rej.reason)
            lines.append(f"  {clean_slot:<12}  {clean_dev}  {clean_reason}")

    # Left over & stations held by another process
    lines.append("")
    if result.left_over:
        preview = ", ".join(sanitize_terminal_text(n) for n in result.left_over[:10])
        more = f" (+{len(result.left_over) - 10} more)" if len(result.left_over) > 10 else ""
        lines.append(f"Left over ({len(result.left_over)}): {preview}{more}")
    else:
        lines.append("Left over (0): none")

    if result.held_by_other:
        held_preview = ", ".join(sanitize_terminal_text(n) for n in result.held_by_other[:10])
        held_more = (
            f" (+{len(result.held_by_other) - 10} more)" if len(result.held_by_other) > 10 else ""
        )
        lines.append(
            f"Held by another process ({len(result.held_by_other)}): {held_preview}{held_more}"
        )

    # Throughput / timing metrics (R5)
    lines.append("")
    lines.append("Metrics:")
    avg_s = (
        f"{result.avg_seconds_per_card:.1f}s" if result.avg_seconds_per_card is not None else "N/A"
    )
    lines.append(f"  Time per card:  {avg_s}")
    lines.append(f"  Cards per hour: {result.cards_per_hour:.1f}")
    if result.mb_per_s_by_reader:
        lines.append("  MB/s per reader:")
        for slot_name, speed in sorted(result.mb_per_s_by_reader.items()):
            clean_slot = sanitize_terminal_text(slot_name)
            lines.append(f"    {clean_slot:<12}  {speed:6.1f} MB/s")
    else:
        lines.append("  MB/s per reader: N/A")

    if result.labels_path is not None:
        lines.append(f"  Labels CSV:     {sanitize_terminal_text(result.labels_path)}")
    if result.deadline_reached:
        lines.append("  Status:         ended at series time limit (deadline reached)")

    pending_stations = [rec for rec in result.written if rec.token_status == "pending"]
    if pending_stations:
        st_names = ", ".join(sanitize_terminal_text(rec.station_name) for rec in pending_stations)
        batch_arg = (
            sanitize_terminal_text(result.batch_path)
            if result.batch_path is not None
            else "<batch.toml>"
        )
        lines.append("")
        lines.append(
            f"Fleet token pending ({len(pending_stations)}): {st_names} — run "
            f"'provision.py enrol {batch_arg} --station <name>' for each medium once the "
            "fleet administration server is reachable."
        )
    return "\n".join(lines)


# ── Helpers for secrets, confirmation, and reader identity ───────────────────


def _resolve_batch_secrets_once(
    spec: batch.BatchSpec,
    remaining_names: Sequence[str],
    *,
    secret_command: str | Sequence[str] | None,
    redactor: SecretRedactor,
    prompt_text: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
) -> tuple[dict[str, GatewayLoginSecret], dict[str, WifiSecret]]:
    """Resolve every gateway_login and wifi reference once per batch in memory (R4)."""
    rem_set = set(remaining_names)
    gw_refs: list[str] = []
    wifi_refs: list[str] = []
    for st in spec.stations:
        if st.name not in rem_set:
            continue
        if st.gateway_login not in gw_refs:
            gw_refs.append(st.gateway_login)
        if st.wifi is not None and st.wifi not in wifi_refs:
            wifi_refs.append(st.wifi)

    resolver = SecretResolver.from_environment(
        cli_command=secret_command,
        redactor=redactor,
        prompt_text=prompt_text,
        prompt_secret=prompt_secret,
    )
    gw_map: dict[str, GatewayLoginSecret] = {}
    for ref in gw_refs:
        gw_map[ref] = resolver.resolve_gateway_login(ref)
    wifi_map: dict[str, WifiSecret] = {}
    for ref in wifi_refs:
        wifi_map[ref] = resolver.resolve_wifi(ref)
    return gw_map, wifi_map


def _reader_identity(disk: disks.DiskInfo, *, by_path_dir: Path) -> str:
    """Return stable reader identifier from ``/dev/disk/by-path`` (with LUN, R1)."""
    resolved = disks.resolve_disk_by_path(disk, by_path_dir=by_path_dir)
    if resolved:
        return resolved
    if disk.usb_port:
        return f"usb:{disk.usb_port}:{disk.name}"
    return disk.real_path


def _inspect_bundle_bootloader_for_prompt(
    root_img: Path,
    *,
    bootloader_config_path: Path,
    python_runner: disks.SubprocessRunner,
    redactor: SecretRedactor,
) -> tuple[tuple[str, str] | None, str | None]:
    """Return ``((date, sha256), None)`` or ``(None, reason)`` for the readers prompt."""
    try:
        payload = bootloader.extract_bootloader_from_root_img(root_img, redactor=redactor)
        with staging.private_staging_dir(prefix="silvasonic-bootloader-") as priv_root:
            built = bootloader.build_bootloader_staging_dir(
                payload,
                priv_root,
                config_path=bootloader_config_path,
                runner=python_runner,
                redactor=redactor,
            )
            return (built.date, built.sha256), None
    except bootloader.BootloaderError as exc:
        return None, sanitize_terminal_text(redactor.redact(str(exc)))


def _compute_bundle_bootloader_sha(
    root_img: Path,
    *,
    bootloader_config_path: Path,
    python_runner: disks.SubprocessRunner,
    redactor: SecretRedactor,
) -> tuple[str, str] | None:
    """Return ``(date, sha256)`` of the bundle's configured bootloader, or ``None`` if absent."""
    bl_meta, _err = _inspect_bundle_bootloader_for_prompt(
        root_img,
        bootloader_config_path=bootloader_config_path,
        python_runner=python_runner,
        redactor=redactor,
    )
    return bl_meta


def _build_series_confirmation_prompt(
    *,
    spec: batch.BatchSpec,
    bundle_release: str,
    source: SeriesSource,
    parallel: int,
    remaining_count: int,
    target_count: int,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    readers_bl_info: tuple[int, str, str] | None = None,
    readers_bundle_has_bl: bool = True,
    readers_bl_error: str | None = None,
    fleet_admin_url_missing: bool = False,
    batch_path: Path,
) -> str:
    """Build the single initial confirmation prompt for ``write-many`` (D2, D3, D3a)."""
    count_desc = (
        f"{target_count} of {remaining_count} remaining"
        if target_count < remaining_count
        else f"{remaining_count} remaining"
    )
    lines = [
        f"Batch:         {spec.batch_id} (group={spec.group})",
        f"Bundle:        {bundle_release}",
        f"Stations left: {count_desc}",
        f"Source:        {source} (up to {parallel} in parallel)",
    ]
    if fleet_admin_url_missing:
        lines.append(
            "Fleet token:   SILVASONIC_FLEET_ADMIN_URL / --fleet-admin-url is not set "
            "(batch sets fleet_url); media will be written without fleet.env "
            f"(token: pending) and will need 'provision.py enrol {batch_path} --station <name>' "
            "afterwards."
        )
    if source == "usb":
        bl_label = bootloader_mode or "auto"
        lines.append(f"Bootloader:    {bl_label} (first step per board before its medium)")
        lines.append(
            "Auto-take rule (no further question per board): only a medium that appears after "
            "this confirmation as the single disk of a Raspberry Pi 5 board in USB boot mode, "
            "sized 64 GB nominal to 2 TB, and blank (no partition table) or factory-formatted "
            "(one empty FAT or exFAT partition with no files; unreadable counts as not blank). "
            "Everything else (files, other partitions, Silvasonic media, interrupted media, two "
            "media, or no medium) is left untouched and named with its port. "
            "--wipe is not available in write-many."
        )
    else:
        if readers_bl_info is not None:
            board_count, bl_date, bl_sha = readers_bl_info
            lines.append(
                f"Bootloaders:   {board_count} board(s) recorded on this workstation with this "
                f"bundle's bootloader ({bl_date}, sha256={bl_sha[:12]}...)."
            )
        elif not readers_bundle_has_bl:
            if (
                readers_bl_error
                and "does not contain the Raspberry Pi 5 bootloader files (rpi-eeprom)"
                not in readers_bl_error
            ):
                lines.append(f"Bootloaders:   0 board(s) verified ({readers_bl_error}).")
            else:
                lines.append(
                    "Bootloaders:   0 board(s) verified (bundle does not contain rpi-eeprom)."
                )
        lines.append(
            "WARNING:       A Raspberry Pi 5 without this bundle's bootloader may not start. "
            "write-many --source readers cannot check more because a card does not know its "
            f"board. Run 'provision.py bootloader {batch_path}' (or use a bootloader card) "
            "for new boards first."
        )
        lines.append(
            "Auto-take rule (no further question per card): only a removable USB or MMC medium "
            "inserted into a reader after this confirmation, sized 64 GB nominal to 2 TB, and "
            "blank (no partition table) or factory-formatted (one empty FAT or exFAT partition "
            "with no files; unreadable counts as not blank). Everything else (files, other "
            "partitions, Silvasonic media, interrupted media) is left untouched and named with "
            "its reader. Each reader is never reused until its card is taken out. "
            "--wipe is not available in write-many."
        )
    lines.append("Start series writing with these rules? [y/N]: ")
    return "\n".join(lines)


def _is_sudo_err_text(msg: str) -> bool:
    low = msg.lower()
    return (
        "a password is required" in low
        or "password is required" in low
        or "no tty present" in low
        or "a terminal is required" in low
    )


def _install_sigint_counter(
    install_handler: bool,
) -> tuple[list[int], Any, bool]:
    """Install a flag-only SIGINT handler that NEVER raises (R7)."""
    counts = [0]

    def _on_sigint(_signum: int, _frame: Any) -> None:
        counts[0] += 1

    prev: Any = None
    installed = False
    if install_handler and threading.current_thread() is threading.main_thread():
        with contextlib.suppress(OSError, ValueError):
            prev = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
            installed = True
    return counts, prev, installed


def _restore_sigint(prev: Any, installed: bool) -> None:
    if installed and prev is not None:
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGINT, prev)


# ── D1-D4 & R0-R8: write-many orchestrator ───────────────────────────────────


def write_many(
    batch_path: Path,
    *,
    source: SeriesSource = "usb",
    parallel: int = DEFAULT_PARALLEL,
    count: int | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    labels_out: Path | None = None,
    follow: bool | None = None,
    gadget_dir: Path | None = None,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    model_cache: Path | None = None,
    secret_command: str | Sequence[str] | None = None,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: writer.ConfirmFn | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    inspector_runner: writer.InspectorRunner | None = None,
    child_runner: writer.ChildRunner | None = None,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    sudo_session: SudoSession | None = None,
    persistence_tsv: Path = DEFAULT_PERSISTENCE_TSV,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    by_path_dir: Path = disks.DEFAULT_BY_PATH_DIR,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    usb_disk_timeout_s: float = disks.APPEAR_TIMEOUT_S,
    settle_s: float = disks.SETTLE_S,
    poll_interval_s: float = 0.25,
    json_mode: bool = False,
    output_stream: TextIO | None = None,
    is_tty: bool | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    install_sigint_handler: bool = True,
    interrupt_counter: list[int] | None = None,
    stop_check: Callable[[], bool] | None = None,
    max_wait_s: float = DEFAULT_SERIES_MAX_WAIT_S,
    max_polls: int | None = None,
    stop_after_idle_polls: int | None = None,
    follow_timeout_s: float = lifecycle.FOLLOW_TIMEOUT_S,
    follow_poll_interval_s: float | None = None,
    _allow_sparse_file_for_tests: bool = False,
) -> SeriesWriteResult:
    """Write a series of station media with one confirmation (mass1 D1-D4, R0-R8)."""
    if source not in {"usb", "readers"}:
        raise SeriesError(f"invalid --source {source!r} (expected 'usb' or 'readers')")
    if parallel < 1:
        raise SeriesError(f"--parallel must be at least 1, got {parallel}")
    if count is not None and count < 1:
        raise SeriesError(f"--count must be at least 1, got {count}")
    if source == "readers" and bootloader_mode is not None:
        raise SeriesError("--bootloader only applies to --source usb")
    if labels_out is not None:
        _validate_labels_out_path(labels_out)

    redactor = SecretRedactor()
    ask = confirm_fn if confirm_fn is not None else (prompt_stderr if json_mode else input)
    effective_prompt_text = (
        prompt_text if prompt_text is not None else (prompt_stderr if json_mode else None)
    )
    display = SeriesDisplay(
        stream=output_stream,
        json_mode=json_mode,
        is_tty=is_tty,
        redactor=redactor,
    )

    # 1. Validate batch and unpack/verify bundle ONCE for the entire series (R8).
    spec0, issues0 = batch.parse_and_validate_batch(batch_path)
    if spec0 is None or issues0:
        formatted = "; ".join(redactor.redact(i.format_line(batch_path)) for i in issues0)
        raise SeriesError(f"invalid batch file: {formatted}")

    prepared = bundle_cache.prepare_bundle_and_models(
        spec0.bundle_path,
        expected_sha256=spec0.bundle_sha256,
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_source_cache=model_cache,
        redactor=redactor,
        required_platform=required_platform,
    )
    spec, issues = batch.parse_and_validate_batch(
        batch_path,
        known_profiles=prepared.profile_slugs,
        max_microphones=prepared.max_microphones,
    )
    if spec is None or issues:
        formatted = "; ".join(redactor.redact(i.format_line(batch_path)) for i in issues)
        raise SeriesError(f"batch failed release-aware validation: {formatted}")

    # Validate fleet admin URL before confirmation (matching write).
    resolved_admin_url: str | None = None
    if spec.fleet_url is not None or fleet_admin_url is not None:
        resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
    fleet_admin_url_missing = spec.fleet_url is not None and resolved_admin_url is None

    lp = ledger.ledger_path_for_batch(batch_path)
    candidates = [(st.name, st.host) for st in spec.stations]
    remaining_count, remaining_names = ledger.count_remaining_stations(
        lp, batch_id=spec.batch_id, candidates=candidates
    )
    if remaining_count == 0:
        held_at_start = ledger.list_externally_held_stations(
            lp, batch_id=spec.batch_id, candidates=candidates
        )
        if labels_out is not None:
            write_labels_csv(batch_path, labels_out, redactor=redactor)
        empty_res = SeriesWriteResult(
            batch_id=spec.batch_id,
            source=source,
            written=(),
            failed=(),
            rejected=(),
            left_over=(),
            elapsed_seconds=0.0,
            avg_seconds_per_card=None,
            cards_per_hour=0.0,
            mb_per_s_by_reader={},
            interrupted=False,
            exit_code=3 if held_at_start else 0,
            labels_path=str(labels_out) if labels_out is not None else None,
            held_by_other=tuple(held_at_start),
            batch_path=str(batch_path),
        )
        display.emit_summary(empty_res)
        return empty_res

    target_count = min(count, remaining_count) if count is not None else remaining_count

    effective_cache = cache_dir if cache_dir is not None else bundle_cache.default_cache_dir()
    effective_bl_cache = (
        bootloader_state_path
        if bootloader_state_path is not None
        else bootloader.default_bootloader_cache_path(effective_cache)
    )

    rpiboot_bin: str | None = None
    resolved_gadget: Path | None = None
    pre_bl_payload: bootloader.BootloaderPayload | None = None
    effective_bl_mode: bootloader.BootloaderMode = (
        bootloader_mode if bootloader_mode is not None else "auto"
    )
    readers_bl_info: tuple[int, str, str] | None = None
    readers_bundle_has_bl = True
    readers_bl_error: str | None = None

    if source == "usb":
        rpiboot_bin = shutil.which("rpiboot")
        if rpiboot_bin is None:
            raise disks.RpibootError("rpiboot is not installed on PATH")
        resolved_gadget = disks.find_rpiboot_gadget(Path(rpiboot_bin), gadget_dir=gadget_dir)
        if effective_bl_mode != "never":
            pre_bl_payload = bootloader.extract_bootloader_from_root_img(
                prepared.root_img_path, redactor=redactor
            )
    else:
        bl_meta, readers_bl_error = _inspect_bundle_bootloader_for_prompt(
            prepared.root_img_path,
            bootloader_config_path=bootloader_config_path,
            python_runner=python_runner,
            redactor=redactor,
        )
        if bl_meta is not None:
            bl_date, bl_sha = bl_meta
            board_cnt = bootloader.count_boards_with_bootloader(effective_bl_cache, sha256=bl_sha)
            readers_bl_info = (board_cnt, bl_date, bl_sha)
        else:
            readers_bundle_has_bl = False

    # 2. Snapshot pre-confirmation disks BEFORE asking AND immediately AFTER the answer (M4, M-A),
    #    retrying transient lsblk errors and failing closed rather than using an empty baseline.
    pre_disks_before: list[disks.DiskInfo] = []
    if source == "readers":
        pre_disks_before = _snapshot_reader_baseline(facts_reader, sleep_fn=sleep_fn)

    prompt = _build_series_confirmation_prompt(
        spec=spec,
        bundle_release=prepared.bundle_manifest.release,
        source=source,
        parallel=parallel,
        remaining_count=remaining_count,
        target_count=target_count,
        bootloader_mode=effective_bl_mode if source == "usb" else None,
        readers_bl_info=readers_bl_info,
        readers_bundle_has_bl=readers_bundle_has_bl,
        readers_bl_error=readers_bl_error,
        fleet_admin_url_missing=fleet_admin_url_missing,
        batch_path=batch_path,
    )
    answer = ask(prompt).strip().lower()
    if answer not in {"y", "yes"}:
        raise SeriesAbortedError("write-many cancelled by operator; no medium touched")

    pre_confirm_disks: list[disks.DiskInfo] = []
    if source == "readers":
        pre_disks_after = _snapshot_reader_baseline(facts_reader, sleep_fn=sleep_fn)
        merged_pre: dict[str, disks.DiskInfo] = {}
        for d in (*pre_disks_before, *pre_disks_after):
            merged_pre[d.real_path] = d
        pre_confirm_disks = list(merged_pre.values())

    # 3. Resolve runtime secrets ONCE per batch in memory only (R4).
    gw_secrets, wifi_secrets = _resolve_batch_secrets_once(
        spec,
        remaining_names,
        secret_command=secret_command,
        redactor=redactor,
        prompt_text=effective_prompt_text,
        prompt_secret=prompt_secret,
    )

    # 4. Sudo authentication once at the start + keepalive (R3).
    active_sudo = (
        sudo_session
        if sudo_session is not None
        else SudoSession(enabled=not _allow_sparse_file_for_tests)
    )
    if not active_sudo.authenticate():
        raise SeriesError("sudo authentication failed; refusing to start series")
    active_sudo.start_keepalive()

    # 5. Flag-only SIGINT handler (R7: never raises).
    if interrupt_counter is not None:
        sigint_counts = interrupt_counter
        prev_sigint: Any = None
        installed_sigint = False
    else:
        sigint_counts, prev_sigint, installed_sigint = _install_sigint_counter(
            install_sigint_handler
        )

    display.emit_event(
        {
            "event": "start",
            "batch_id": spec.batch_id,
            "source": source,
            "parallel": parallel,
            "remaining": remaining_count,
            "target_count": target_count,
        },
        plain_message=(
            f"Series started: batch {spec.batch_id}, source={source}, "
            f"target={target_count}, parallel={parallel}."
        ),
    )

    run_start = monotonic()
    state_lock = threading.Lock()
    in_flight_station_names: set[str] = set()
    active_popens: set[subprocess.Popen[bytes]] = set()
    rpiboot_active_keys: set[str] = set()
    written_records: list[SeriesWrittenRecord] = []
    failed_records: list[SeriesFailedRecord] = []
    rejected_records: list[SeriesRejectedRecord] = []
    reader_bytes_and_seconds: dict[str, list[tuple[int, float]]] = {}
    hard_stop_event = threading.Event()
    deadline_reached_flag = [False]
    sudo_reauth_failed_flag = [False]
    soft_stop_announced = False
    hard_stop_announced = False

    def _register_popen(popen: subprocess.Popen[bytes] | None) -> None:
        with state_lock:
            if popen is None:
                active_popens.difference_update({p for p in active_popens if p.poll() is not None})
            else:
                active_popens.add(popen)

    def _terminate_running_popens() -> None:
        with state_lock:
            targets = list(active_popens)
        for p in targets:
            writer.stop_child_via_stdin_and_signal(p)
        for p in targets:
            if p.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    p.wait(timeout=1.0)
            if p.poll() is None:
                with contextlib.suppress(OSError):
                    p.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    p.wait(timeout=0.5)

    atexit.register(_terminate_running_popens)

    def _check_interrupts(active_count: int) -> tuple[bool, bool]:
        nonlocal soft_stop_announced, hard_stop_announced
        cnt = sigint_counts[0]
        if cnt >= 2:
            if not hard_stop_announced:
                hard_stop_announced = True
                hard_stop_event.set()
                with state_lock:
                    has_rpiboot = bool(rpiboot_active_keys)
                if has_rpiboot:
                    msg2 = (
                        "Second interrupt received: stopping other writes immediately, "
                        "but letting running bootloader flash/rpiboot finish within its "
                        f"time limit (at most {rpiboot_timeout_s} s) before exiting; keep the "
                        "board connected."
                    )
                else:
                    msg2 = "Second interrupt received: stopping running writes immediately."
                display.emit_event(
                    {"event": "interrupt", "count": 2, "waiting_rpiboot": has_rpiboot},
                    plain_message=msg2,
                )
                _terminate_running_popens()
            return True, True
        if cnt == 1:
            if not soft_stop_announced:
                soft_stop_announced = True
                if source == "usb":
                    msg1 = (
                        f"Interrupt received: no new board will start; waiting for "
                        f"{active_count} running operation(s) to finish (a running bootloader "
                        f"flash always finishes within its time limit of {rpiboot_timeout_s} s, "
                        "keep the board connected; press Ctrl-C again to stop other running "
                        "writes)."
                    )
                else:
                    msg1 = (
                        f"Interrupt received: no new medium will start; waiting for "
                        f"{active_count} running medium(s) to finish "
                        "(press Ctrl-C again to stop immediately)."
                    )
                display.emit_event(
                    {"event": "interrupt", "count": 1, "running": active_count},
                    plain_message=msg1,
                )
            return True, False
        return False, False

    def _inspect_disk(dev_path: Path) -> writer_child.DiskInspection:
        if inspector_runner is not None:
            return inspector_runner(dev_path, redactor=redactor)
        if _allow_sparse_file_for_tests:
            return writer_child.inspect_target_disk(
                dev_path,
                facts_reader=facts_reader,
                redactor=redactor,
                _allow_sparse_file_for_tests=True,
            )
        remaining_s = max(1.0, max_wait_s - max(0.0, monotonic() - run_start))
        inspect_timeout = min(DEFAULT_INSPECT_TIMEOUT_S, remaining_s)
        return writer.run_sudo_inspector(
            dev_path,
            redactor=redactor,
            sudo_non_interactive=True,
            shield_sigint=True,
            popen_register=_register_popen,
            stop_check=hard_stop_event.is_set,
            timeout_s=inspect_timeout,
            monotonic=monotonic,
        )

    def _handle_sudo_reauth_if_needed(active_threads: Mapping[str, threading.Thread]) -> bool:
        """Pause new starts, drain running media, then prompt sudo alone (R3).

        Returns False if re-authentication failed and the series must stop.
        """
        if not active_sudo.reauth_needed:
            return True
        if active_threads:
            return True
        display.emit_event(
            {"event": "sudo_reauth", "state": "prompting"},
            plain_message="sudo authentication expired: re-authenticating at terminal...",
        )
        display.pause_for_prompt()
        ok = active_sudo.reauthenticate()
        display.resume_after_prompt()
        if ok:
            display.emit_event(
                {"event": "sudo_reauth", "state": "resumed"},
                plain_message="sudo re-authenticated; resuming series.",
            )
            return True
        display.emit_event(
            {"event": "sudo_reauth", "state": "failed"},
            plain_message="sudo re-authentication failed; ending series.",
        )
        sudo_reauth_failed_flag[0] = True
        return False

    try:
        with shield_helper_subprocesses_from_sigint():
            if source == "readers":
                _run_readers_loop(
                    batch_path=batch_path,
                    spec=spec,
                    prepared=prepared,
                    lp=lp,
                    candidates=candidates,
                    target_count=target_count,
                    parallel=parallel,
                    gw_secrets=gw_secrets,
                    wifi_secrets=wifi_secrets,
                    fleet_admin_url=fleet_admin_url,
                    fleet_transport=fleet_transport,
                    facts_reader=facts_reader,
                    inspect_disk_fn=_inspect_disk,
                    child_runner=child_runner,
                    persistence_tsv=persistence_tsv,
                    required_platform=required_platform,
                    sys_usb_root=sys_usb_root,
                    sys_block_root=sys_block_root,
                    by_path_dir=by_path_dir,
                    settle_s=settle_s,
                    poll_interval_s=poll_interval_s,
                    monotonic=monotonic,
                    sleep_fn=sleep_fn,
                    display=display,
                    redactor=redactor,
                    active_sudo=active_sudo,
                    state_lock=state_lock,
                    in_flight_station_names=in_flight_station_names,
                    written_records=written_records,
                    failed_records=failed_records,
                    rejected_records=rejected_records,
                    reader_bytes_and_seconds=reader_bytes_and_seconds,
                    register_popen=_register_popen,
                    check_interrupts=_check_interrupts,
                    handle_sudo_reauth=_handle_sudo_reauth_if_needed,
                    hard_stop_event=hard_stop_event,
                    sigint_counts=sigint_counts,
                    deadline_reached_flag=deadline_reached_flag,
                    pre_confirm_disks=pre_confirm_disks,
                    stop_check=stop_check,
                    max_wait_s=max_wait_s,
                    max_polls=max_polls,
                    terminate_popens=_terminate_running_popens,
                    stop_after_idle_polls=stop_after_idle_polls,
                    _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
                )
            else:
                assert rpiboot_bin is not None and resolved_gadget is not None
                _run_usb_loop(
                    batch_path=batch_path,
                    spec=spec,
                    prepared=prepared,
                    lp=lp,
                    candidates=candidates,
                    target_count=target_count,
                    parallel=parallel,
                    rpiboot_bin=rpiboot_bin,
                    resolved_gadget=resolved_gadget,
                    rpiboot_timeout_s=rpiboot_timeout_s,
                    bootloader_mode=effective_bl_mode,
                    pre_bl_payload=pre_bl_payload,
                    bootloader_cache_path=effective_bl_cache,
                    bootloader_config_path=bootloader_config_path,
                    gw_secrets=gw_secrets,
                    wifi_secrets=wifi_secrets,
                    fleet_admin_url=fleet_admin_url,
                    fleet_transport=fleet_transport,
                    facts_reader=facts_reader,
                    inspect_disk_fn=_inspect_disk,
                    child_runner=child_runner,
                    rpiboot_runner=rpiboot_runner,
                    python_runner=python_runner,
                    persistence_tsv=persistence_tsv,
                    required_platform=required_platform,
                    sys_usb_root=sys_usb_root,
                    sys_block_root=sys_block_root,
                    replug_prompt_after_s=replug_prompt_after_s,
                    replug_timeout_s=replug_timeout_s,
                    usb_disk_timeout_s=usb_disk_timeout_s,
                    settle_s=settle_s,
                    poll_interval_s=poll_interval_s,
                    monotonic=monotonic,
                    sleep_fn=sleep_fn,
                    display=display,
                    redactor=redactor,
                    active_sudo=active_sudo,
                    state_lock=state_lock,
                    in_flight_station_names=in_flight_station_names,
                    written_records=written_records,
                    failed_records=failed_records,
                    rejected_records=rejected_records,
                    reader_bytes_and_seconds=reader_bytes_and_seconds,
                    register_popen=_register_popen,
                    rpiboot_active_keys=rpiboot_active_keys,
                    check_interrupts=_check_interrupts,
                    handle_sudo_reauth=_handle_sudo_reauth_if_needed,
                    hard_stop_event=hard_stop_event,
                    sigint_counts=sigint_counts,
                    deadline_reached_flag=deadline_reached_flag,
                    stop_check=stop_check,
                    max_wait_s=max_wait_s,
                    max_polls=max_polls,
                    terminate_popens=_terminate_running_popens,
                    stop_after_idle_polls=stop_after_idle_polls,
                    _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
                )
    finally:
        _terminate_running_popens()
        atexit.unregister(_terminate_running_popens)
        active_sudo.stop_keepalive()
        _restore_sigint(prev_sigint, installed_sigint)

    elapsed = max(0.0, monotonic() - run_start)
    _rem_cnt, left_over_names = ledger.count_remaining_stations(
        lp, batch_id=spec.batch_id, candidates=candidates
    )
    held_by_other_names = ledger.list_externally_held_stations(
        lp, batch_id=spec.batch_id, candidates=candidates
    )

    avg_s = (
        sum(r.seconds for r in written_records) / len(written_records) if written_records else None
    )
    cards_per_hour = (
        len(written_records) / (elapsed / 3600.0) if (written_records and elapsed > 0.0) else 0.0
    )
    mb_per_s_by_reader: dict[str, float] = {}
    for slot_lbl, pairs in reader_bytes_and_seconds.items():
        tot_b = sum(b for b, _ in pairs)
        tot_s = sum(s for _, s in pairs)
        if tot_s > 0.0 and tot_b > 0:
            mb_per_s_by_reader[slot_lbl] = (tot_b / 1_000_000.0) / tot_s

    was_interrupted = sigint_counts[0] > 0
    deadline_reached = deadline_reached_flag[0]
    if was_interrupted:
        exit_code = 130
    elif held_by_other_names or (
        len(written_records) < target_count
        and (deadline_reached or sudo_reauth_failed_flag[0] or failed_records)
    ):
        exit_code = 3
    else:
        exit_code = 0

    # R0: follow first boots of the whole batch after the last station (USB default) or on request.
    should_follow = (
        follow
        if follow is not None
        else (
            source == "usb"
            and len(left_over_names) == 0
            and len(held_by_other_names) == 0
            and len(written_records) > 0
        )
    )
    follow_res: lifecycle.BatchFollowResult | None = None

    result = SeriesWriteResult(
        batch_id=spec.batch_id,
        source=source,
        written=tuple(written_records),
        failed=tuple(failed_records),
        rejected=tuple(rejected_records),
        left_over=tuple(left_over_names),
        elapsed_seconds=elapsed,
        avg_seconds_per_card=avg_s,
        cards_per_hour=cards_per_hour,
        mb_per_s_by_reader=mb_per_s_by_reader,
        interrupted=was_interrupted,
        exit_code=exit_code,
        labels_path=str(labels_out) if labels_out is not None else None,
        follow_result=None,
        deadline_reached=deadline_reached,
        held_by_other=tuple(held_by_other_names),
        batch_path=str(batch_path),
    )
    # L-A: emit the end summary BEFORE writing labels so an unexpected late labels I/O error
    # never loses the summary table, MB/s figures, or JSON summary event.
    display.emit_summary(result)

    if labels_out is not None:
        try:
            write_labels_csv(batch_path, labels_out, redactor=redactor)
        except Exception as exc:
            err_msg = sanitize_terminal_text(redactor.redact(str(exc)))
            display.emit_event(
                {"event": "labels_error", "path": str(labels_out), "message": err_msg},
                plain_message=(
                    f"Error: could not write labels CSV {labels_out}: {err_msg} "
                    f"(run 'provision.py labels {batch_path} --out <file.csv>' to export it)."
                ),
            )
            result = SeriesWriteResult(
                batch_id=result.batch_id,
                source=result.source,
                written=result.written,
                failed=result.failed,
                rejected=result.rejected,
                left_over=result.left_over,
                elapsed_seconds=result.elapsed_seconds,
                avg_seconds_per_card=result.avg_seconds_per_card,
                cards_per_hour=result.cards_per_hour,
                mb_per_s_by_reader=result.mb_per_s_by_reader,
                interrupted=result.interrupted,
                exit_code=result.exit_code if result.exit_code != 0 else 1,
                labels_path=None,
                follow_result=result.follow_result,
                deadline_reached=result.deadline_reached,
                held_by_other=result.held_by_other,
                batch_path=result.batch_path,
            )

    if should_follow and not was_interrupted:
        follow_stream = sys.stderr if json_mode else (output_stream or sys.stdout)

        def _emit_follow(line: str) -> None:
            safe = redactor.redact(line)
            if json_mode:
                display.emit_event({"event": "follow", "message": safe})
            else:
                follow_stream.write(safe + "\n")
                follow_stream.flush()

        try:
            follow_res = lifecycle.follow_batch_first_boots(
                batch_path,
                fleet_admin_url=fleet_admin_url,
                fleet_transport=fleet_transport,
                progress_fn=_emit_follow,
                redactor=redactor,
                timeout_s=follow_timeout_s,
                poll_interval_s=follow_poll_interval_s,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                install_sigint_handler=install_sigint_handler,
            )
        except Exception as exc:
            _emit_follow(
                f"Batch {spec.batch_id}: first-boot follow ended with an error ({exc}); "
                "all written media are verified."
            )
        result = SeriesWriteResult(
            batch_id=result.batch_id,
            source=result.source,
            written=result.written,
            failed=result.failed,
            rejected=result.rejected,
            left_over=result.left_over,
            elapsed_seconds=result.elapsed_seconds,
            avg_seconds_per_card=result.avg_seconds_per_card,
            cards_per_hour=result.cards_per_hour,
            mb_per_s_by_reader=result.mb_per_s_by_reader,
            interrupted=result.interrupted,
            exit_code=result.exit_code,
            labels_path=result.labels_path,
            follow_result=follow_res,
            deadline_reached=result.deadline_reached,
            held_by_other=result.held_by_other,
            batch_path=result.batch_path,
        )

    return result


# ── Readers loop (R1, R2, D3, D4, R5, R7) ────────────────────────────────────


def _run_readers_loop(
    *,
    batch_path: Path,
    spec: batch.BatchSpec,
    prepared: bundle_cache.PreparedBundle,
    lp: Path,
    candidates: Sequence[tuple[str, str]],
    target_count: int,
    parallel: int,
    gw_secrets: Mapping[str, GatewayLoginSecret],
    wifi_secrets: Mapping[str, WifiSecret],
    fleet_admin_url: str | None,
    fleet_transport: fleet_client.HttpTransport | None,
    facts_reader: disks.DiskFactsReader,
    inspect_disk_fn: Callable[[Path], writer_child.DiskInspection],
    child_runner: writer.ChildRunner | None,
    persistence_tsv: Path,
    required_platform: str,
    sys_usb_root: Path,
    sys_block_root: Path,
    by_path_dir: Path,
    settle_s: float,
    poll_interval_s: float,
    monotonic: Callable[[], float],
    sleep_fn: Callable[[float], None],
    display: SeriesDisplay,
    redactor: SecretRedactor,
    active_sudo: SudoSession,
    state_lock: threading.Lock,
    in_flight_station_names: set[str],
    written_records: list[SeriesWrittenRecord],
    failed_records: list[SeriesFailedRecord],
    rejected_records: list[SeriesRejectedRecord],
    reader_bytes_and_seconds: dict[str, list[tuple[int, float]]],
    register_popen: writer.PopenRegisterFn,
    check_interrupts: Callable[[int], tuple[bool, bool]],
    handle_sudo_reauth: Callable[[Mapping[str, threading.Thread]], bool],
    hard_stop_event: threading.Event,
    sigint_counts: list[int],
    deadline_reached_flag: list[bool],
    pre_confirm_disks: Sequence[disks.DiskInfo],
    stop_check: Callable[[], bool] | None,
    max_wait_s: float,
    max_polls: int | None,
    terminate_popens: Callable[[], None],
    stop_after_idle_polls: int | None,
    _allow_sparse_file_for_tests: bool,
) -> None:
    """Discover cards inserted after confirmation into numbered readers and write in parallel."""
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=max_wait_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )
    device_to_rid: dict[str, str] = {}
    reader_state: dict[
        str, Literal["idle", "baseline_occupied", "inspecting", "writing", "awaiting_removal"]
    ] = {}
    reader_numbers: dict[str, int] = {}
    next_reader_num = 1
    active_threads: dict[str, threading.Thread] = {}
    pending_settle: dict[str, tuple[float, str, int]] = {}
    batch_exhausted = [False]
    idle_polls = 0
    last_poll_warning: str | None = None

    def _slot_label(rid: str) -> str:
        nonlocal next_reader_num
        if rid not in reader_numbers:
            reader_numbers[rid] = next_reader_num
            next_reader_num += 1
        return f"Reader {reader_numbers[rid]}"

    # D3 / M4 / F6: baseline snapshot taken before and right after confirmation.
    # Host system disks and internal non-removable data disks stay silent; removable
    # USB/MMC cards already present in a reader before confirmation are left untouched
    # and named with their reader.
    for d in pre_confirm_disks:
        if d.disk_type != "disk" or d.size_bytes <= 0:
            continue
        rid = _reader_identity(d, by_path_dir=by_path_dir)
        device_to_rid[d.real_path] = rid
        if (
            d.has_swap()
            or d.has_dm_crypt_lvm_holder()
            or d.system_mountpoints()
            or not _is_removable_reader_candidate(d)
        ):
            reader_state[rid] = "baseline_occupied"
            continue
        slot_lbl = _slot_label(rid)
        reason = "present before confirmation; remove and re-insert to write"
        clean_dev = sanitize_terminal_text(redactor.redact(d.path))
        reader_state[rid] = "baseline_occupied"
        rejected_records.append(
            SeriesRejectedRecord(
                slot=slot_lbl,
                reader_id=rid,
                device_path=clean_dev,
                reason=reason,
            )
        )
        display.update_slot(
            slot=slot_lbl,
            reader_id=rid,
            station="-",
            step="rejected",
            percent=None,
            detail=f"left untouched: {reason}",
            event_kind="rejected",
            extra_json={"device": clean_dev, "reason": reason},
        )

    def _worker_inspect_and_write_reader(
        rid: str,
        slot_lbl: str,
        disk: disks.DiskInfo,
    ) -> None:
        # M-C: run disk inspection inside the reader's worker thread so a hanging card
        # never blocks Ctrl-C, the series deadline, or sibling readers.
        display.update_slot(
            slot=slot_lbl,
            reader_id=rid,
            station="-",
            step="inspect",
            percent=5,
        )
        try:
            inspection = inspect_disk_fn(Path(disk.path))
        except writer.SudoAuthRequiredError:
            active_sudo.mark_reauth_needed()
            with state_lock:
                reader_state[rid] = "idle"
            return
        except Exception as exc:
            if hard_stop_event.is_set():
                with state_lock:
                    reader_state[rid] = "idle"
                return
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            with state_lock:
                rejected_records.append(
                    SeriesRejectedRecord(
                        slot=slot_lbl,
                        reader_id=rid,
                        device_path=disk.path,
                        reason=reason,
                    )
                )
                reader_state[rid] = "awaiting_removal"
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station="-",
                step="rejected",
                percent=None,
                detail=f"left untouched: {reason}",
                event_kind="rejected",
                extra_json={"device": disk.path, "reason": reason},
            )
            return

        blank_probe = (
            inspection.blank_probe
            if inspection.blank_probe is not None
            else disks.probe_blank_or_factory_formatted(
                Path(inspection.disk.real_path),
                inspection.disk,
                inspection.station_probe,
                redactor=redactor,
            )
        )
        ineligible_reason = disks.check_series_medium_eligibility(
            inspection.disk, blank_probe, source="readers"
        )
        if ineligible_reason is not None:
            clean_reason = sanitize_terminal_text(redactor.redact(ineligible_reason))
            clean_dev = sanitize_terminal_text(redactor.redact(inspection.disk.path))
            with state_lock:
                rejected_records.append(
                    SeriesRejectedRecord(
                        slot=slot_lbl,
                        reader_id=rid,
                        device_path=clean_dev,
                        reason=clean_reason,
                    )
                )
                reader_state[rid] = "awaiting_removal"
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station="-",
                step="rejected",
                percent=None,
                detail=f"left untouched: {clean_reason}",
                event_kind="rejected",
                extra_json={"device": clean_dev, "reason": clean_reason},
            )
            return

        if (
            hard_stop_event.is_set()
            or sigint_counts[0] >= 1
            or active_sudo.reauth_needed
            or budget.should_stop()
            or budget.expired()
        ):
            with state_lock:
                reader_state[rid] = "idle"
            return

        # R2: claim station under ledger lock BEFORE a byte is written.
        exhausted_here = False
        with state_lock:
            if (len(written_records) + len(in_flight_station_names)) >= target_count:
                reader_state[rid] = "idle"
                return
            reservation = ledger.reserve_station_for_write(
                lp,
                batch_id=spec.batch_id,
                candidates=candidates,
                in_flight_names=tuple(in_flight_station_names),
            )
            if reservation is None:
                batch_exhausted[0] = True
                reader_state[rid] = "idle"
                exhausted_here = True
            else:
                in_flight_station_names.add(reservation.name)
                reader_state[rid] = "writing"
        if exhausted_here:
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station="-",
                step="exhausted",
                percent=None,
                detail="no unclaimed stations left in batch; card left untouched",
                event_kind="exhausted",
            )
            return
        assert reservation is not None

        display.update_slot(
            slot=slot_lbl,
            reader_id=rid,
            station=reservation.name,
            step="claimed",
            percent=10,
        )
        st_spec = next(st for st in spec.stations if st.name == reservation.name)
        gw = gw_secrets[st_spec.gateway_login]
        wifi = wifi_secrets[st_spec.wifi] if st_spec.wifi is not None else None
        t0 = monotonic()
        medium_touched = [False]
        _write_steps = {
            "writing",
            "clear-table",
            "bootsel",
            "boot-a",
            "root-a",
            "boot-b",
            "root-b",
            "machine-id-a",
            "machine-id-b",
            "data",
            "gpt",
        }
        try:
            link_speed = disks.resolve_disk_usb_speed(
                inspection.disk, sys_block_root=sys_block_root, sys_usb_root=sys_usb_root
            )
            discovery_ctx = writer._DiscoveryContext(way="reader", disk_link_speed=link_speed)

            def _on_step(step_name: str, pct: int) -> None:
                if step_name in _write_steps:
                    medium_touched[0] = True
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=rid,
                    station=reservation.name,
                    step=step_name,
                    percent=pct,
                )

            def _on_notice(raw_msg: str) -> None:
                text = raw_msg.strip()
                if not text or writer._parse_child_step_progress(text) is not None:
                    return
                clean_msg = sanitize_terminal_text(redactor.redact(text))
                if not clean_msg:
                    return
                display.emit_event(
                    {
                        "event": "notice",
                        "slot": slot_lbl,
                        "reader_id": rid,
                        "station": reservation.name,
                        "message": clean_msg,
                    },
                    plain_message=f"{slot_lbl} ({reservation.name}): {clean_msg}",
                )

            res = writer.write_station(
                batch_path,
                station_name=reservation.name,
                fleet_admin_url=fleet_admin_url,
                fleet_transport=fleet_transport,
                facts_reader=facts_reader,
                child_runner=child_runner,
                persistence_tsv=persistence_tsv,
                required_platform=required_platform,
                sys_usb_root=sys_usb_root,
                sys_block_root=sys_block_root,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                progress_fn=_on_notice,
                pre_validated_spec=spec,
                pre_prepared_bundle=prepared,
                pre_discovered=(inspection, discovery_ctx),
                pre_reserved_station=reservation,
                pre_resolved_secrets=(gw, wifi),
                skip_confirmation=True,
                require_series_blank_eligibility=True,
                series_source="readers",
                sudo_non_interactive=True,
                in_flight_names=tuple(in_flight_station_names),
                release_claim_on_midwrite_error=True,
                popen_register=register_popen,
                step_callback=_on_step,
                shield_sigint=True,
                child_stop_check=hard_stop_event.is_set,
                shared_redactor=redactor,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            )
            elapsed_s = max(res.total_seconds, monotonic() - t0)
            write_bytes = (
                res.images_bytes
                if (res.images_bytes is not None and res.images_bytes > 0)
                else res.total_bytes
            )
            write_s = (
                res.images_seconds
                if (res.images_seconds is not None and res.images_seconds > 0.0)
                else elapsed_s
            )
            mb_s = (write_bytes / 1_000_000.0) / write_s if write_s > 0.0 else 0.0
            rec = SeriesWrittenRecord(
                slot=slot_lbl,
                reader_id=rid,
                station_name=res.station_name,
                station_id=res.station_id,
                host=res.host,
                way="reader",
                seconds=elapsed_s,
                total_bytes=res.total_bytes,
                mb_per_s=mb_s,
                token_status=res.token_status,
                token_pending_reason=res.token_pending_reason,
                token_may_exist_on_server=res.token_may_exist_on_server,
            )
            with state_lock:
                written_records.append(rec)
                reader_bytes_and_seconds.setdefault(slot_lbl, []).append((write_bytes, write_s))
                reader_state[rid] = "awaiting_removal"
            msg = f"take out: {res.station_name}, …{res.short_id}"
            if res.token_status == "pending":
                reason_tag = f": {res.token_pending_reason}" if res.token_pending_reason else ""
                msg = f"{msg} (token pending{reason_tag})"
            extra_done: dict[str, Any] = {
                "station_id": res.station_id,
                "short_id": res.short_id,
                "host": res.host,
                "action": "take out",
                "seconds": round(elapsed_s, 3),
                "mb_per_s": round(mb_s, 2),
            }
            if res.token_status is not None:
                extra_done["token_status"] = res.token_status
            if res.token_pending_reason is not None:
                extra_done["token_pending_reason"] = res.token_pending_reason
            if res.token_may_exist_on_server:
                extra_done["token_may_exist_on_server"] = True
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station=res.station_name,
                step="done",
                percent=100,
                detail=msg,
                event_kind="finished",
                extra_json=extra_done,
            )
        except writer.SudoAuthRequiredError:
            active_sudo.mark_reauth_needed()
            with state_lock:
                batch_exhausted[0] = False
                reader_state[rid] = "idle"
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station=reservation.name,
                step="paused",
                percent=None,
                detail="sudo re-authentication required; waiting for running writes",
                event_kind="sudo_reauth",
            )
        except BaseException as exc:
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            if isinstance(exc, KeyboardInterrupt):
                reason = reason or "interrupted"
            may_carry_identity = not isinstance(
                exc,
                (
                    disks.DiskRefusalError,
                    writer.PreWriteInterruptError,
                    writer.SudoAuthRequiredError,
                ),
            ) and (
                medium_touched[0]
                or isinstance(
                    exc,
                    (
                        writer.PostWriteInterruptError,
                        writer_child.WriterChildError,
                        writer.WriteError,
                    ),
                )
            )
            with state_lock:
                batch_exhausted[0] = False
                failed_records.append(
                    SeriesFailedRecord(
                        slot=slot_lbl,
                        reader_id=rid,
                        station_name=reservation.name,
                        reason=reason,
                        may_carry_identity=may_carry_identity,
                    )
                )
                reader_state[rid] = "awaiting_removal"
            fail_detail = f"{reason} (station returned to queue)"
            fail_extra: dict[str, Any] = {"reason": reason}
            if may_carry_identity:
                fail_detail = (
                    f"{fail_detail}; {slot_lbl} ({reservation.name}) medium may carry this "
                    f"station's identity and {_IDENTITY_MEDIUM_REMEDY}"
                )
                fail_extra["may_carry_identity"] = True
            display.update_slot(
                slot=slot_lbl,
                reader_id=rid,
                station=reservation.name,
                step="failed",
                percent=None,
                detail=fail_detail,
                event_kind="failed",
                extra_json=fail_extra,
            )
        finally:
            with state_lock:
                in_flight_station_names.discard(reservation.name)

    while True:
        # Reap finished worker threads.
        for rid, thr in list(active_threads.items()):
            if not thr.is_alive():
                thr.join()
                del active_threads[rid]

        soft_stop, hard_stop = check_interrupts(len(active_threads))
        if hard_stop:
            for thr in list(active_threads.values()):
                thr.join(timeout=5.0)
            return

        with state_lock:
            done_so_far = len(written_records)
            is_exhausted = batch_exhausted[0]

        if budget.expired():
            deadline_reached_flag[0] = True
            display.emit_event(
                {"event": "deadline", "max_wait_s": max_wait_s},
                plain_message=(
                    f"Series time limit reached ({max_wait_s:.0f}s): stopping running "
                    "operations and ending series."
                ),
            )
            hard_stop_event.set()
            terminate_popens()
            for thr in list(active_threads.values()):
                thr.join(timeout=0.5)
            return
        if budget.should_stop():
            hard_stop_event.set()
            terminate_popens()
            for thr in list(active_threads.values()):
                thr.join(timeout=0.5)
            return
        # F5: check exit conditions BEFORE prompting for sudo re-authentication so a
        # password is never requested after Ctrl-C or after the last station finishes.
        if (soft_stop or done_so_far >= target_count) and not active_threads:
            return
        if is_exhausted and not active_threads:
            rem_now, _ = ledger.count_remaining_stations(
                lp, batch_id=spec.batch_id, candidates=candidates
            )
            if rem_now == 0:
                display.emit_event(
                    {
                        "event": "exhausted",
                        "message": (
                            "No unclaimed stations remain in batch (all stations written or "
                            "claimed by another process); ending series."
                        ),
                    },
                    plain_message=(
                        "No unclaimed stations remain in batch (all stations written or "
                        "claimed by another process); ending series."
                    ),
                )
                return
            with state_lock:
                batch_exhausted[0] = False
                is_exhausted = False

        if not handle_sudo_reauth(active_threads):
            for thr in list(active_threads.values()):
                thr.join(timeout=5.0)
            return

        # Poll current disks (R1: empty multi-slot disks have size_bytes == 0 -> not media).
        # M2: transient lsblk failure must never bring down running sibling writes.
        try:
            all_disks = facts_reader()
        except Exception as exc:
            warn = sanitize_terminal_text(redactor.redact(str(exc)))
            if warn != last_poll_warning:
                last_poll_warning = warn
                display.emit_event(
                    {"event": "poll_warning", "message": warn},
                    plain_message=f"Disk poll warning (keeping running writes alive): {warn}",
                )
            try:
                budget.record_poll("write_many(readers)")
            except poll.PollCapExceededError:
                hard_stop_event.set()
                terminate_popens()
                for thr in list(active_threads.values()):
                    thr.join(timeout=0.5)
                raise
            budget.sleep_and_track(sleep_fn, poll_interval_s, active_workers=bool(active_threads))
            continue
        last_poll_warning = None

        present_media: dict[str, disks.DiskInfo] = {}
        present_real_paths: set[str] = set()
        for d in all_disks:
            if d.disk_type != "disk" or d.size_bytes <= 0:
                continue
            present_real_paths.add(d.real_path)
            raw_rid = _reader_identity(d, by_path_dir=by_path_dir)
            # M3: keep the active/occupied reader identity for a physical device even if
            # udev finishes creating its /dev/disk/by-path symlink on a later poll.
            with state_lock:
                existing_rid = device_to_rid.get(d.real_path)
                if existing_rid is not None and reader_state.get(existing_rid, "idle") in {
                    "baseline_occupied",
                    "inspecting",
                    "writing",
                    "awaiting_removal",
                }:
                    rid = existing_rid
                else:
                    rid = raw_rid
                    device_to_rid[d.real_path] = rid
            present_media[rid] = d

        # D4: only transition awaiting_removal / baseline_occupied -> idle once card is removed.
        with state_lock:
            for rid, st_val in list(reader_state.items()):
                if st_val in {"baseline_occupied", "awaiting_removal"} and rid not in present_media:
                    reader_state[rid] = "idle"
                    for rp, mapped_rid in list(device_to_rid.items()):
                        if mapped_rid == rid and rp not in present_real_paths:
                            del device_to_rid[rp]
                    if rid in reader_numbers:
                        display.update_slot(
                            slot=f"Reader {reader_numbers[rid]}",
                            reader_id=rid,
                            station="-",
                            step="ready",
                            percent=None,
                            detail="insert next card",
                        )

        # Drop settle timers for removed or no-longer-idle readers.
        with state_lock:
            for s_rid in list(pending_settle):
                if s_rid not in present_media or reader_state.get(s_rid, "idle") != "idle":
                    del pending_settle[s_rid]

        started_any = False
        if (
            not soft_stop
            and not is_exhausted
            and not active_sudo.reauth_needed
            and (done_so_far + len(active_threads)) < target_count
            and len(active_threads) < parallel
        ):
            for rid in sorted(present_media):
                if len(active_threads) >= parallel:
                    break
                if (done_so_far + len(active_threads)) >= target_count:
                    break
                with state_lock:
                    cur_state = reader_state.get(rid, "idle")
                if cur_state != "idle":
                    continue
                disk = present_media[rid]
                # Skip host system disks silently before assigning a reader number.
                if disk.has_swap() or disk.has_dm_crypt_lvm_holder() or disk.system_mountpoints():
                    with state_lock:
                        reader_state[rid] = "baseline_occupied"
                    pending_settle.pop(rid, None)
                    continue

                # D1/R10: let udev and desktop automounters settle before inspecting a card,
                # matching `write` and `--source usb`, without blocking sibling readers.
                if settle_s > 0.0:
                    entry = pending_settle.get(rid)
                    if entry is None or entry[1] != disk.real_path or entry[2] != disk.size_bytes:
                        pending_settle[rid] = (monotonic(), disk.real_path, disk.size_bytes)
                        continue
                    if (monotonic() - entry[0]) < settle_s:
                        continue
                    del pending_settle[rid]

                slot_lbl = _slot_label(rid)
                with state_lock:
                    reader_state[rid] = "inspecting"
                thr = threading.Thread(
                    target=_worker_inspect_and_write_reader,
                    args=(rid, slot_lbl, disk),
                    name=f"silvasonic-reader-{rid}",
                    daemon=True,
                )
                active_threads[rid] = thr
                thr.start()
                started_any = True

        if started_any or active_threads or (pending_settle and not soft_stop and not is_exhausted):
            idle_polls = 0
        else:
            idle_polls += 1
            if stop_after_idle_polls is not None and idle_polls >= stop_after_idle_polls:
                return

        try:
            budget.record_poll("write_many(readers)")
        except poll.PollCapExceededError:
            hard_stop_event.set()
            terminate_popens()
            for thr in list(active_threads.values()):
                thr.join(timeout=0.5)
            raise
        budget.sleep_and_track(sleep_fn, poll_interval_s, active_workers=bool(active_threads))


# ── USB-C series loop (R0, R2, D3, D3a, R5, R7) ─────────────────────────────


def _run_usb_loop(
    *,
    batch_path: Path,
    spec: batch.BatchSpec,
    prepared: bundle_cache.PreparedBundle,
    lp: Path,
    candidates: Sequence[tuple[str, str]],
    target_count: int,
    parallel: int,
    rpiboot_bin: str,
    resolved_gadget: Path,
    rpiboot_timeout_s: int,
    bootloader_mode: bootloader.BootloaderMode,
    pre_bl_payload: bootloader.BootloaderPayload | None,
    bootloader_cache_path: Path,
    bootloader_config_path: Path,
    gw_secrets: Mapping[str, GatewayLoginSecret],
    wifi_secrets: Mapping[str, WifiSecret],
    fleet_admin_url: str | None,
    fleet_transport: fleet_client.HttpTransport | None,
    facts_reader: disks.DiskFactsReader,
    inspect_disk_fn: Callable[[Path], writer_child.DiskInspection],
    child_runner: writer.ChildRunner | None,
    rpiboot_runner: disks.SubprocessRunner,
    python_runner: disks.SubprocessRunner,
    persistence_tsv: Path,
    required_platform: str,
    sys_usb_root: Path,
    sys_block_root: Path,
    replug_prompt_after_s: float,
    replug_timeout_s: float,
    usb_disk_timeout_s: float,
    settle_s: float,
    poll_interval_s: float,
    monotonic: Callable[[], float],
    sleep_fn: Callable[[float], None],
    display: SeriesDisplay,
    redactor: SecretRedactor,
    active_sudo: SudoSession,
    state_lock: threading.Lock,
    in_flight_station_names: set[str],
    written_records: list[SeriesWrittenRecord],
    failed_records: list[SeriesFailedRecord],
    rejected_records: list[SeriesRejectedRecord],
    reader_bytes_and_seconds: dict[str, list[tuple[int, float]]],
    register_popen: writer.PopenRegisterFn,
    rpiboot_active_keys: set[str],
    check_interrupts: Callable[[int], tuple[bool, bool]],
    handle_sudo_reauth: Callable[[Mapping[str, threading.Thread]], bool],
    hard_stop_event: threading.Event,
    sigint_counts: list[int],
    deadline_reached_flag: list[bool],
    stop_check: Callable[[], bool] | None,
    max_wait_s: float,
    max_polls: int | None,
    terminate_popens: Callable[[], None],
    stop_after_idle_polls: int | None,
    _allow_sparse_file_for_tests: bool,
) -> None:
    """Discover Pi 5 boards in USB boot mode, flash bootloader, write medium in parallel (R0)."""
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=max_wait_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )
    finished_board_serials: set[str] = set()
    active_board_serials: set[str] = set()
    active_threads: dict[str, threading.Thread] = {}
    # Port -> serial_lower for boards that failed/rejected and must be unplugged first.
    rejected_ports_waiting_unplug: dict[str, str] = {}
    # L2: boards already in USB disk mode that hit SudoAuthRequiredError and must resume
    # directly at inspection + write once sudo re-authenticates.
    paused_usb_disk_boards: list[
        tuple[bootloader.UsbBootBoard, bootloader.BootloaderOutcome | None, disks.DiskInfo]
    ] = []
    batch_exhausted = [False]
    idle_polls = 0
    last_poll_warning: str | None = None

    def _worker_usb_board(
        board: bootloader.UsbBootBoard,
        reservation: ledger.StationReservation,
        *,
        resume_disk_mode: (
            tuple[bootloader.UsbBootBoard, bootloader.BootloaderOutcome | None, disks.DiskInfo]
            | None
        ) = None,
    ) -> None:
        serial_key = board.serial.strip().lower()
        slot_lbl = f"port {board.usb_port}"
        st_spec = next(st for st in spec.stations if st.name == reservation.name)
        gw = gw_secrets[st_spec.gateway_login]
        wifi = wifi_secrets[st_spec.wifi] if st_spec.wifi is not None else None
        t0 = monotonic()
        handed_to_writer = False
        in_disk_mode_target: (
            tuple[bootloader.UsbBootBoard, bootloader.BootloaderOutcome | None, disks.DiskInfo]
            | None
        ) = resume_disk_mode
        try:
            if resume_disk_mode is not None:
                returned_board, bl_outcome, expected_disk = resume_disk_mode
                slot_lbl = f"port {returned_board.usb_port}"
                # F1: re-read disks after sudo pause and require the exact same disk on
                # the board's USB port (same port, serial, size, diskseq) before touching it!
                resumed_disks = _read_disks_with_retry(facts_reader, sleep_fn=sleep_fn)
                on_board_now = [
                    d
                    for d in resumed_disks
                    if d.disk_type == "disk"
                    and d.size_bytes > 0
                    and disks.resolve_disk_usb_port(d, sys_block_root=sys_block_root)
                    == returned_board.usb_port
                ]
                matched = [
                    d
                    for d in on_board_now
                    if d.serial == expected_disk.serial
                    and d.size_bytes == expected_disk.size_bytes
                    and (expected_disk.diskseq is None or d.diskseq == expected_disk.diskseq)
                ]
                if len(on_board_now) != 1 or len(matched) != 1:
                    reason = (
                        f"board …{returned_board.serial_suffix} (port {returned_board.usb_port}) "
                        "medium changed or disconnected during sudo pause; unplug and reconnect "
                        "the board in USB boot mode to retry"
                    )
                    with state_lock:
                        failed_records.append(
                            SeriesFailedRecord(
                                slot=slot_lbl,
                                reader_id=returned_board.usb_port,
                                station_name=reservation.name,
                                reason=reason,
                            )
                        )
                        rejected_ports_waiting_unplug[returned_board.usb_port] = serial_key
                    display.update_slot(
                        slot=slot_lbl,
                        reader_id=returned_board.usb_port,
                        station=reservation.name,
                        step="failed",
                        percent=None,
                        detail=f"{reason} (station returned to queue)",
                        event_kind="failed",
                        extra_json={"reason": reason},
                    )
                    return
                chosen_disk = matched[0]
                in_disk_mode_target = (returned_board, bl_outcome, chosen_disk)
            else:
                # Step 1: Bootloader (skipped if already current in bootloaders.json or never).
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=board.usb_port,
                    station=reservation.name,
                    step="bootloader",
                    percent=5,
                    detail=f"board …{board.serial_suffix}",
                )

                def _bl_progress(msg: str) -> None:
                    step_nm = (
                        "replug"
                        if "return in usb" in msg.lower() or "unplug" in msg.lower()
                        else "bootloader"
                    )
                    pct = 10 if step_nm == "replug" else 6
                    display.update_slot(
                        slot=slot_lbl,
                        reader_id=board.usb_port,
                        station=reservation.name,
                        step=step_nm,
                        percent=pct,
                        detail=msg,
                    )

                with state_lock:
                    rpiboot_active_keys.add(serial_key)
                try:
                    returned_board, bl_outcome = bootloader.ensure_board_bootloader(
                        board,
                        root_img=prepared.root_img_path,
                        mode=bootloader_mode,
                        rpiboot_bin=rpiboot_bin,
                        cache_path=bootloader_cache_path,
                        pinned_usb_port=None,
                        config_path=bootloader_config_path,
                        sys_usb_root=sys_usb_root,
                        rpiboot_timeout_s=rpiboot_timeout_s,
                        replug_prompt_after_s=replug_prompt_after_s,
                        replug_timeout_s=replug_timeout_s,
                        rpiboot_runner=rpiboot_runner,
                        python_runner=python_runner,
                        progress_fn=_bl_progress,
                        redactor=redactor,
                        monotonic=monotonic,
                        sleep_fn=sleep_fn,
                        sudo_non_interactive=True,
                        wait_for_replug=True,
                        # F2: first Ctrl-C lets an already-claimed board finish replug & write;
                        # only the second Ctrl-C or deadline aborts the wait.
                        stop_check=lambda: hard_stop_event.is_set() or sigint_counts[0] >= 2,
                        # Review 2 F2: no new bootloader flash may start after the 1st Ctrl-C.
                        pre_flash_stop_check=(
                            lambda: hard_stop_event.is_set() or sigint_counts[0] >= 1
                        ),
                        pre_extracted_payload=pre_bl_payload,
                    )
                finally:
                    with state_lock:
                        rpiboot_active_keys.discard(serial_key)
                slot_lbl = f"port {returned_board.usb_port}"

                if hard_stop_event.is_set() or sigint_counts[0] >= 2:
                    return

                # Step 2: Boot into USB mass-storage mode and find the single medium on this port.
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=returned_board.usb_port,
                    station=reservation.name,
                    step="usb-disk",
                    percent=12,
                    detail=f"board …{returned_board.serial_suffix}",
                )
                before_disks = _read_disks_with_retry(facts_reader, sleep_fn=sleep_fn)
                with state_lock:
                    rpiboot_active_keys.add(serial_key)
                try:
                    returned_board = writer.enter_usb_disk_mode(
                        returned_board,
                        rpiboot_bin=rpiboot_bin,
                        gadget_dir=resolved_gadget,
                        rpiboot_timeout_s=rpiboot_timeout_s,
                        sys_usb_root=sys_usb_root,
                        replug_timeout_s=replug_timeout_s,
                        sudo_non_interactive=True,
                        redactor=redactor,
                        runner=rpiboot_runner,
                        progress_fn=_bl_progress,
                        monotonic=monotonic,
                        sleep_fn=sleep_fn,
                        stop_check=lambda: hard_stop_event.is_set() or sigint_counts[0] >= 2,
                    )
                    slot_lbl = f"port {returned_board.usb_port}"
                finally:
                    with state_lock:
                        rpiboot_active_keys.discard(serial_key)

                if hard_stop_event.is_set() or sigint_counts[0] >= 2:
                    return

                def _on_this_port(candidate: disks.DiskInfo) -> bool:
                    return (
                        disks.resolve_disk_usb_port(candidate, sys_block_root=sys_block_root)
                        == returned_board.usb_port
                    )

                appeared = disks.wait_for_new_disk(
                    before_disks,
                    facts_reader=facts_reader,
                    disk_filter=_on_this_port,
                    timeout_s=usb_disk_timeout_s,
                    settle_s=settle_s,
                    poll_interval_s=poll_interval_s,
                    monotonic=monotonic,
                    sleep_fn=sleep_fn,
                    stop_check=lambda: hard_stop_event.is_set() or sigint_counts[0] >= 2,
                )
                if not appeared:
                    reason = (
                        f"no medium appeared on board …{returned_board.serial_suffix} "
                        f"(port {returned_board.usb_port})"
                    )
                    with state_lock:
                        rejected_records.append(
                            SeriesRejectedRecord(
                                slot=slot_lbl,
                                reader_id=returned_board.usb_port,
                                device_path=slot_lbl,
                                reason=reason,
                            )
                        )
                        rejected_ports_waiting_unplug[returned_board.usb_port] = serial_key
                    display.update_slot(
                        slot=slot_lbl,
                        reader_id=returned_board.usb_port,
                        station="-",
                        step="rejected",
                        percent=None,
                        detail=f"left alone: {reason}",
                        event_kind="rejected",
                        extra_json={"device": slot_lbl, "reason": reason},
                    )
                    return

                all_after = _read_disks_with_retry(facts_reader, sleep_fn=sleep_fn)
                on_port_all = [
                    d
                    for d in all_after
                    if d.disk_type == "disk"
                    and d.size_bytes > 0
                    and disks.resolve_disk_usb_port(d, sys_block_root=sys_block_root)
                    == returned_board.usb_port
                ]
                if len(appeared) > 1 or len(on_port_all) > 1:
                    multi = on_port_all if len(on_port_all) > 1 else appeared
                    listing = ", ".join(d.path for d in multi)
                    reason = (
                        f"two or more media on board …{returned_board.serial_suffix} "
                        f"(port {returned_board.usb_port}): {listing}"
                    )
                    with state_lock:
                        rejected_records.append(
                            SeriesRejectedRecord(
                                slot=slot_lbl,
                                reader_id=returned_board.usb_port,
                                device_path=listing,
                                reason=reason,
                            )
                        )
                        rejected_ports_waiting_unplug[returned_board.usb_port] = serial_key
                    display.update_slot(
                        slot=slot_lbl,
                        reader_id=returned_board.usb_port,
                        station="-",
                        step="rejected",
                        percent=None,
                        detail=f"left alone: {reason}",
                        event_kind="rejected",
                        extra_json={"device": listing, "reason": reason},
                    )
                    return

                chosen_disk = appeared[0]
                in_disk_mode_target = (returned_board, bl_outcome, chosen_disk)
            inspection = inspect_disk_fn(Path(chosen_disk.path))
            # F1 defense-in-depth: confirm inspected disk still belongs to returned_board's port
            # and matches chosen_disk's identity even if hot-swapped between poll and inspect.
            inspected_port = disks.resolve_disk_usb_port(
                inspection.disk, sys_block_root=sys_block_root
            )
            if (
                inspected_port != returned_board.usb_port
                or inspection.disk.serial != chosen_disk.serial
                or inspection.disk.size_bytes != chosen_disk.size_bytes
                or (
                    chosen_disk.diskseq is not None
                    and inspection.disk.diskseq != chosen_disk.diskseq
                )
            ):
                reason = (
                    f"board …{returned_board.serial_suffix} (port {returned_board.usb_port}) "
                    "medium identity changed before write; unplug and reconnect board to retry"
                )
                with state_lock:
                    failed_records.append(
                        SeriesFailedRecord(
                            slot=slot_lbl,
                            reader_id=returned_board.usb_port,
                            station_name=reservation.name,
                            reason=reason,
                        )
                    )
                    rejected_ports_waiting_unplug[returned_board.usb_port] = serial_key
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=returned_board.usb_port,
                    station=reservation.name,
                    step="failed",
                    percent=None,
                    detail=f"{reason} (station returned to queue)",
                    event_kind="failed",
                    extra_json={"reason": reason},
                )
                return
            blank_probe = (
                inspection.blank_probe
                if inspection.blank_probe is not None
                else disks.probe_blank_or_factory_formatted(
                    Path(inspection.disk.real_path),
                    inspection.disk,
                    inspection.station_probe,
                    redactor=redactor,
                )
            )
            ineligible_reason = disks.check_series_medium_eligibility(
                inspection.disk, blank_probe, source="usb"
            )
            if ineligible_reason is not None:
                reason = sanitize_terminal_text(
                    redactor.redact(f"port {returned_board.usb_port}: {ineligible_reason}")
                )
                clean_dev = sanitize_terminal_text(redactor.redact(inspection.disk.path))
                with state_lock:
                    rejected_records.append(
                        SeriesRejectedRecord(
                            slot=slot_lbl,
                            reader_id=returned_board.usb_port,
                            device_path=clean_dev,
                            reason=reason,
                        )
                    )
                    rejected_ports_waiting_unplug[returned_board.usb_port] = serial_key
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=returned_board.usb_port,
                    station="-",
                    step="rejected",
                    percent=None,
                    detail=f"left untouched: {reason}",
                    event_kind="rejected",
                    extra_json={"device": clean_dev, "reason": reason},
                )
                return

            # Step 3: Write medium using `write`'s exact code (D1).
            link_speed = disks.resolve_disk_usb_speed(
                inspection.disk, sys_block_root=sys_block_root, sys_usb_root=sys_usb_root
            )
            discovery_ctx = writer._DiscoveryContext(
                way="usb",
                board=returned_board,
                bootloader_outcome=bl_outcome,
                disk_link_speed=link_speed,
            )

            medium_touched = [False]
            _write_steps = {
                "writing",
                "clear-table",
                "bootsel",
                "boot-a",
                "root-a",
                "boot-b",
                "root-b",
                "machine-id-a",
                "machine-id-b",
                "data",
                "gpt",
            }

            def _on_step(step_name: str, pct: int) -> None:
                if step_name in _write_steps:
                    medium_touched[0] = True
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=returned_board.usb_port,
                    station=reservation.name,
                    step=step_name,
                    percent=pct,
                )

            def _on_notice(raw_msg: str) -> None:
                text = raw_msg.strip()
                if not text or writer._parse_child_step_progress(text) is not None:
                    return
                clean_msg = sanitize_terminal_text(redactor.redact(text))
                if not clean_msg:
                    return
                display.emit_event(
                    {
                        "event": "notice",
                        "slot": slot_lbl,
                        "reader_id": returned_board.usb_port,
                        "station": reservation.name,
                        "message": clean_msg,
                    },
                    plain_message=f"{slot_lbl} ({reservation.name}): {clean_msg}",
                )

            handed_to_writer = True
            res = writer.write_station(
                batch_path,
                station_name=reservation.name,
                rpiboot=True,
                fleet_admin_url=fleet_admin_url,
                fleet_transport=fleet_transport,
                facts_reader=facts_reader,
                child_runner=child_runner,
                persistence_tsv=persistence_tsv,
                required_platform=required_platform,
                sys_usb_root=sys_usb_root,
                sys_block_root=sys_block_root,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                progress_fn=_on_notice,
                pre_validated_spec=spec,
                pre_prepared_bundle=prepared,
                pre_discovered=(inspection, discovery_ctx),
                pre_reserved_station=reservation,
                pre_resolved_secrets=(gw, wifi),
                skip_confirmation=True,
                require_series_blank_eligibility=True,
                series_source="usb",
                sudo_non_interactive=True,
                in_flight_names=tuple(in_flight_station_names),
                release_claim_on_midwrite_error=True,
                popen_register=register_popen,
                step_callback=_on_step,
                shield_sigint=True,
                child_stop_check=hard_stop_event.is_set,
                shared_redactor=redactor,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            )
            elapsed_s = max(res.total_seconds, monotonic() - t0)
            write_bytes = (
                res.images_bytes
                if (res.images_bytes is not None and res.images_bytes > 0)
                else res.total_bytes
            )
            write_s = (
                res.images_seconds
                if (res.images_seconds is not None and res.images_seconds > 0.0)
                else elapsed_s
            )
            mb_s = (write_bytes / 1_000_000.0) / write_s if write_s > 0.0 else 0.0
            rec = SeriesWrittenRecord(
                slot=slot_lbl,
                reader_id=returned_board.usb_port,
                station_name=res.station_name,
                station_id=res.station_id,
                host=res.host,
                way="usb",
                seconds=elapsed_s,
                total_bytes=res.total_bytes,
                mb_per_s=mb_s,
                board_serial_suffix=returned_board.serial_suffix,
                token_status=res.token_status,
                token_pending_reason=res.token_pending_reason,
                token_may_exist_on_server=res.token_may_exist_on_server,
            )
            with state_lock:
                written_records.append(rec)
                finished_board_serials.add(serial_key)
                reader_bytes_and_seconds.setdefault(slot_lbl, []).append((write_bytes, write_s))
            msg = f"unplug: {res.station_name}, …{res.short_id}"
            if res.token_status == "pending":
                reason_tag = f": {res.token_pending_reason}" if res.token_pending_reason else ""
                msg = f"{msg} (token pending{reason_tag})"
            extra_done_u: dict[str, Any] = {
                "station_id": res.station_id,
                "short_id": res.short_id,
                "host": res.host,
                "board_serial_suffix": returned_board.serial_suffix,
                "action": "unplug",
                "seconds": round(elapsed_s, 3),
                "mb_per_s": round(mb_s, 2),
            }
            if res.token_status is not None:
                extra_done_u["token_status"] = res.token_status
            if res.token_pending_reason is not None:
                extra_done_u["token_pending_reason"] = res.token_pending_reason
            if res.token_may_exist_on_server:
                extra_done_u["token_may_exist_on_server"] = True
            display.update_slot(
                slot=slot_lbl,
                reader_id=returned_board.usb_port,
                station=res.station_name,
                step="done",
                percent=100,
                detail=msg,
                event_kind="finished",
                extra_json=extra_done_u,
            )
        except (writer.SudoAuthRequiredError, bootloader.BootloaderSudoRequiredError):
            if in_disk_mode_target is not None:
                with state_lock:
                    paused_usb_disk_boards.append(in_disk_mode_target)
            active_sudo.mark_reauth_needed()
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=reservation.name,
                step="paused",
                percent=None,
                detail="sudo re-authentication required; waiting for running writes",
                event_kind="sudo_reauth",
            )
        except disks.RpibootError as exc:
            if _is_sudo_err_text(str(exc)):
                active_sudo.mark_reauth_needed()
            else:
                reason = sanitize_terminal_text(redactor.redact(str(exc)))
                with state_lock:
                    failed_records.append(
                        SeriesFailedRecord(
                            slot=slot_lbl,
                            reader_id=board.usb_port,
                            station_name=reservation.name,
                            reason=reason,
                        )
                    )
                    rejected_ports_waiting_unplug[board.usb_port] = serial_key
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=board.usb_port,
                    station=reservation.name,
                    step="failed",
                    percent=None,
                    detail=f"{reason} (station returned to queue)",
                    event_kind="failed",
                    extra_json={"reason": reason},
                )
        except bootloader.BootloaderInterruptedError as exc:
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            if not handed_to_writer and (hard_stop_event.is_set() or sigint_counts[0] >= 1):
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=board.usb_port,
                    station=reservation.name,
                    step="cancelled",
                    percent=None,
                    detail=reason,
                )
                return
            with state_lock:
                failed_records.append(
                    SeriesFailedRecord(
                        slot=slot_lbl,
                        reader_id=board.usb_port,
                        station_name=reservation.name,
                        reason=reason,
                    )
                )
                rejected_ports_waiting_unplug[board.usb_port] = serial_key
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=reservation.name,
                step="failed",
                percent=None,
                detail=f"{reason} (station returned to queue)",
                event_kind="failed",
                extra_json={"reason": reason},
            )
        except BaseException as exc:
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            if isinstance(exc, KeyboardInterrupt):
                reason = reason or "interrupted"
            may_carry_identity = (
                handed_to_writer
                and not isinstance(
                    exc,
                    (
                        disks.DiskRefusalError,
                        writer.PreWriteInterruptError,
                        writer.SudoAuthRequiredError,
                        bootloader.BootloaderError,
                        bootloader.BootloaderInterruptedError,
                        disks.RpibootError,
                    ),
                )
                and (
                    (locals().get("medium_touched", [False])[0])
                    or isinstance(
                        exc,
                        (
                            writer.PostWriteInterruptError,
                            writer_child.WriterChildError,
                            writer.WriteError,
                        ),
                    )
                )
            )
            with state_lock:
                failed_records.append(
                    SeriesFailedRecord(
                        slot=slot_lbl,
                        reader_id=board.usb_port,
                        station_name=reservation.name,
                        reason=reason,
                        may_carry_identity=may_carry_identity,
                    )
                )
                rejected_ports_waiting_unplug[board.usb_port] = serial_key
            fail_detail_u = f"{reason} (station returned to queue)"
            fail_extra_u: dict[str, Any] = {"reason": reason}
            if may_carry_identity:
                fail_detail_u = (
                    f"{fail_detail_u}; {slot_lbl} ({reservation.name}) medium may carry this "
                    f"station's identity and {_IDENTITY_MEDIUM_REMEDY}"
                )
                fail_extra_u["may_carry_identity"] = True
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=reservation.name,
                step="failed",
                percent=None,
                detail=fail_detail_u,
                event_kind="failed",
                extra_json=fail_extra_u,
            )
        finally:
            if not handed_to_writer:
                with contextlib.suppress(ledger.LedgerError):
                    ledger.release_station_reservation(lp, reservation.name)
            with state_lock:
                if not handed_to_writer or serial_key not in finished_board_serials:
                    batch_exhausted[0] = False
                in_flight_station_names.discard(reservation.name)
                active_board_serials.discard(serial_key)

    def _join_usb_threads(*, non_rpiboot_timeout_s: float) -> None:
        # Never cut off a real running bootloader flash / rpiboot: wait for it to finish
        # within its time limit and record its result before exiting (even at max_wait_s).
        real_rpiboot = rpiboot_runner is run_clean_subprocess
        for skey, thr in list(active_threads.items()):
            with state_lock:
                in_rpiboot = skey in rpiboot_active_keys
            join_s = (
                float(rpiboot_timeout_s) + 20.0
                if (in_rpiboot and real_rpiboot)
                else non_rpiboot_timeout_s
            )
            thr.join(timeout=join_s)

    while True:
        for skey, thr in list(active_threads.items()):
            if not thr.is_alive():
                thr.join()
                del active_threads[skey]

        soft_stop, hard_stop = check_interrupts(len(active_threads))
        if hard_stop:
            _join_usb_threads(non_rpiboot_timeout_s=5.0)
            return

        with state_lock:
            done_so_far = len(written_records)
            is_exhausted = batch_exhausted[0]

        if budget.expired():
            deadline_reached_flag[0] = True
            display.emit_event(
                {"event": "deadline", "max_wait_s": max_wait_s},
                plain_message=(
                    f"Series time limit reached ({max_wait_s:.0f}s): stopping running "
                    "operations and ending series."
                ),
            )
            hard_stop_event.set()
            terminate_popens()
            _join_usb_threads(non_rpiboot_timeout_s=0.5)
            return
        if budget.should_stop():
            hard_stop_event.set()
            terminate_popens()
            _join_usb_threads(non_rpiboot_timeout_s=0.5)
            return
        # F5: check exit conditions BEFORE prompting for sudo re-authentication so a
        # password is never requested after Ctrl-C or after the last station finishes.
        if (soft_stop or done_so_far >= target_count) and not active_threads:
            return
        if is_exhausted and not active_threads:
            rem_now, _ = ledger.count_remaining_stations(
                lp, batch_id=spec.batch_id, candidates=candidates
            )
            if rem_now == 0:
                display.emit_event(
                    {
                        "event": "exhausted",
                        "message": (
                            "No unclaimed stations remain in batch (all stations written or "
                            "claimed by another process); ending series."
                        ),
                    },
                    plain_message=(
                        "No unclaimed stations remain in batch (all stations written or "
                        "claimed by another process); ending series."
                    ),
                )
                return
            with state_lock:
                batch_exhausted[0] = False
                is_exhausted = False

        if not handle_sudo_reauth(active_threads):
            for thr in list(active_threads.values()):
                thr.join(timeout=5.0)
            return

        # M2: transient sysfs poll failure must never abort running sibling writes.
        try:
            boards_now = bootloader.list_rpiboot_boards(sys_usb_root=sys_usb_root)
        except Exception as exc:
            warn = sanitize_terminal_text(redactor.redact(str(exc)))
            if warn != last_poll_warning:
                last_poll_warning = warn
                display.emit_event(
                    {"event": "poll_warning", "message": warn},
                    plain_message=f"USB poll warning (keeping running writes alive): {warn}",
                )
            try:
                budget.record_poll("write_many(usb)")
            except poll.PollCapExceededError:
                hard_stop_event.set()
                terminate_popens()
                _join_usb_threads(non_rpiboot_timeout_s=0.5)
                raise
            budget.sleep_and_track(sleep_fn, poll_interval_s, active_workers=bool(active_threads))
            continue
        last_poll_warning = None

        present_by_port = {b.usb_port: b.serial.strip().lower() for b in boards_now}

        # Clear rejected ports once the offending board has been unplugged or changed.
        with state_lock:
            for port_key, bad_serial in list(rejected_ports_waiting_unplug.items()):
                if present_by_port.get(port_key) != bad_serial:
                    del rejected_ports_waiting_unplug[port_key]

        started_any = False
        if (
            not soft_stop
            and not is_exhausted
            and not active_sudo.reauth_needed
            and (done_so_far + len(active_threads)) < target_count
            and len(active_threads) < parallel
        ):
            # L2: resume boards already in USB disk mode that paused for sudo re-auth first.
            while (
                len(active_threads) < parallel
                and (done_so_far + len(active_threads)) < target_count
            ):
                with state_lock:
                    if not paused_usb_disk_boards:
                        break
                    resumed_target = paused_usb_disk_boards[0]
                    r_board = resumed_target[0]
                    r_skey = r_board.serial.strip().lower()
                    if r_skey in finished_board_serials or r_skey in active_board_serials:
                        paused_usb_disk_boards.pop(0)
                        continue
                    reservation = ledger.reserve_station_for_write(
                        lp,
                        batch_id=spec.batch_id,
                        candidates=candidates,
                        in_flight_names=tuple(in_flight_station_names),
                    )
                    if reservation is None:
                        batch_exhausted[0] = True
                        break
                    paused_usb_disk_boards.pop(0)
                    in_flight_station_names.add(reservation.name)
                    active_board_serials.add(r_skey)
                thr = threading.Thread(
                    target=_worker_usb_board,
                    args=(r_board, reservation),
                    kwargs={"resume_disk_mode": resumed_target},
                    name=f"silvasonic-usb-{r_board.usb_port}",
                    daemon=True,
                )
                active_threads[r_skey] = thr
                thr.start()
                started_any = True

            for board in boards_now:
                if len(active_threads) >= parallel:
                    break
                if (done_so_far + len(active_threads)) >= target_count:
                    break
                skey = board.serial.strip().lower()
                with state_lock:
                    if batch_exhausted[0]:
                        break
                    if skey in finished_board_serials or skey in active_board_serials:
                        continue
                    if any(b.serial.strip().lower() == skey for b, _, _ in paused_usb_disk_boards):
                        continue
                    if rejected_ports_waiting_unplug.get(board.usb_port) == skey:
                        continue
                    reservation = ledger.reserve_station_for_write(
                        lp,
                        batch_id=spec.batch_id,
                        candidates=candidates,
                        in_flight_names=tuple(in_flight_station_names),
                    )
                    if reservation is None:
                        batch_exhausted[0] = True
                        break
                    in_flight_station_names.add(reservation.name)
                    active_board_serials.add(skey)

                thr = threading.Thread(
                    target=_worker_usb_board,
                    args=(board, reservation),
                    name=f"silvasonic-usb-{board.usb_port}",
                    daemon=True,
                )
                active_threads[skey] = thr
                thr.start()
                started_any = True

        with state_lock:
            has_paused_usb = bool(paused_usb_disk_boards)
        if started_any or active_threads or has_paused_usb or active_sudo.reauth_needed:
            idle_polls = 0
        else:
            idle_polls += 1
            if stop_after_idle_polls is not None and idle_polls >= stop_after_idle_polls:
                return

        try:
            budget.record_poll("write_many(usb)")
        except poll.PollCapExceededError:
            hard_stop_event.set()
            terminate_popens()
            _join_usb_threads(non_rpiboot_timeout_s=0.5)
            raise
        budget.sleep_and_track(sleep_fn, poll_interval_s, active_workers=bool(active_threads))


# ── D3a: provision.py bootloader <batch or bundle> ───────────────────────────


@dataclass(frozen=True)
class BootloaderBoardResult:
    """Outcome of updating one board's bootloader in ``provision.py bootloader`` (D3a)."""

    usb_port: str
    serial_suffix: str
    status: Literal["written", "already_current", "failed"]
    bootloader_date: str | None = None
    bootloader_sha256: str | None = None
    seconds: float = 0.0
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (no full serial)."""
        out: dict[str, Any] = {
            "usb_port": self.usb_port,
            "serial_suffix": self.serial_suffix,
            "status": self.status,
            "seconds": round(self.seconds, 3),
        }
        if self.bootloader_date is not None:
            out["bootloader_date"] = self.bootloader_date
        if self.bootloader_sha256 is not None:
            out["bootloader_sha256"] = self.bootloader_sha256
        if self.reason is not None:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True)
class BootloaderSeriesResult:
    """Aggregate result of ``provision.py bootloader <batch or bundle>`` (D3a)."""

    bundle_release: str
    bootloader_date: str
    bootloader_sha256: str
    boards: tuple[BootloaderBoardResult, ...]
    total_recorded_boards: int
    interrupted: bool
    exit_code: int
    deadline_reached: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        flashed = sum(1 for b in self.boards if b.status == "written")
        current = sum(1 for b in self.boards if b.status == "already_current")
        failed = sum(1 for b in self.boards if b.status == "failed")
        out: dict[str, Any] = {
            "event": "summary",
            "bundle_release": self.bundle_release,
            "bootloader_date": self.bootloader_date,
            "bootloader_sha256": self.bootloader_sha256,
            "flashed_count": flashed,
            "already_current_count": current,
            "failed_count": failed,
            "total_recorded_boards": self.total_recorded_boards,
            "interrupted": self.interrupted,
            "exit_code": self.exit_code,
            "boards": [b.to_dict() for b in self.boards],
        }
        if self.deadline_reached:
            out["deadline_reached"] = True
        return out


def flash_bootloaders_many(
    batch_or_bundle_path: Path,
    *,
    count: int | None = None,
    parallel: int = DEFAULT_PARALLEL,
    mode: Literal["auto", "always"] = "auto",
    rpiboot_timeout_s: int = bootloader.BOOTLOADER_RPIBOOT_TIMEOUT_S,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    sudo_session: SudoSession | None = None,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    json_mode: bool = False,
    output_stream: TextIO | None = None,
    is_tty: bool | None = None,
    poll_interval_s: float = 0.25,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    install_sigint_handler: bool = True,
    interrupt_counter: list[int] | None = None,
    stop_check: Callable[[], bool] | None = None,
    max_wait_s: float = DEFAULT_SERIES_MAX_WAIT_S,
    max_polls: int | None = None,
    stop_after_idle_polls: int | None = None,
) -> BootloaderSeriesResult:
    """Update Pi 5 bootloaders on boards without media in USB boot mode (mass1 D3a).

    Uses the exact same verified files from ``root.img``, D2 configuration,
    ``rpiboot -i <serial> -d <dir> -j <meta>``, and workstation cache
    (``bootloaders.json``) as ``write --usb``.
    """
    if parallel < 1:
        raise SeriesError(f"--parallel must be at least 1, got {parallel}")
    if count is not None and count < 1:
        raise SeriesError(f"--count must be at least 1, got {count}")

    redactor = SecretRedactor()
    display = SeriesDisplay(
        stream=output_stream,
        json_mode=json_mode,
        is_tty=is_tty,
        redactor=redactor,
    )

    bundle_path, expected_sha = writer.resolve_bundle_or_batch_target(batch_or_bundle_path)
    verified = bundle_cache.prepare_verified_bundle_images(
        bundle_path,
        expected_sha256=expected_sha,
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        redactor=redactor,
        required_platform=required_platform,
    )
    payload = bootloader.extract_bootloader_from_root_img(verified.root_img_path, redactor=redactor)
    rpiboot_bin = shutil.which("rpiboot")
    if rpiboot_bin is None:
        raise disks.RpibootError("rpiboot is not installed on PATH")

    # Pre-build once to verify D2 config and learn exact bootloader hash for summary/count.
    with staging.private_staging_dir(prefix="silvasonic-bootloader-") as verify_dir:
        verify_built = bootloader.build_bootloader_staging_dir(
            payload,
            verify_dir,
            config_path=bootloader_config_path,
            runner=python_runner,
            redactor=redactor,
        )
        expected_bl_date = verify_built.date
        expected_bl_sha = verify_built.sha256

    effective_cache = cache_dir if cache_dir is not None else bundle_cache.default_cache_dir()
    effective_bl_cache = (
        bootloader_state_path
        if bootloader_state_path is not None
        else bootloader.default_bootloader_cache_path(effective_cache)
    )

    active_sudo = sudo_session if sudo_session is not None else SudoSession(enabled=True)
    if not active_sudo.authenticate():
        raise SeriesError("sudo authentication failed; refusing to start bootloader updates")
    active_sudo.start_keepalive()

    if interrupt_counter is not None:
        sigint_counts = interrupt_counter
        prev_sigint: Any = None
        installed_sigint = False
    else:
        sigint_counts, prev_sigint, installed_sigint = _install_sigint_counter(
            install_sigint_handler
        )

    display.emit_event(
        {
            "event": "start",
            "command": "bootloader",
            "bundle_release": verified.bundle_manifest.release,
            "bootloader_date": expected_bl_date,
            "bootloader_sha256": expected_bl_sha,
            "count": count,
            "parallel": parallel,
        },
        plain_message=(
            f"Bootloader updates ready ({verified.bundle_manifest.release}, "
            f"bootloader {expected_bl_date}, sha256={expected_bl_sha[:12]}...). "
            "Connect Pi 5 boards in USB boot mode (Ctrl-C to finish)."
        ),
    )

    state_lock = threading.Lock()
    finished_serials: set[str] = set()
    active_serials: set[str] = set()
    failed_ports_waiting_unplug: dict[str, str] = {}
    active_threads: dict[str, threading.Thread] = {}
    results: list[BootloaderBoardResult] = []
    idle_polls = 0
    soft_announced = False
    hard_announced = False
    hard_stop_event = threading.Event()
    deadline_reached = False
    sudo_reauth_failed = False
    last_poll_warning: str | None = None
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=max_wait_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )

    def _worker_flash(board: bootloader.UsbBootBoard) -> None:
        skey = board.serial.strip().lower()
        slot_lbl = f"port {board.usb_port}"
        display.update_slot(
            slot=slot_lbl,
            reader_id=board.usb_port,
            station=f"…{board.serial_suffix}",
            step="bootloader",
            percent=20,
        )
        t0 = monotonic()

        def _on_bl_notice(raw_msg: str) -> None:
            clean = sanitize_terminal_text(redactor.redact(raw_msg.strip()))
            if not clean:
                return
            display.emit_event(
                {
                    "event": "notice",
                    "slot": slot_lbl,
                    "reader_id": board.usb_port,
                    "station": f"…{board.serial_suffix}",
                    "message": clean,
                },
                plain_message=f"{slot_lbl} (…{board.serial_suffix}): {clean}",
            )

        try:
            _b, outcome = bootloader.ensure_board_bootloader(
                board,
                root_img=verified.root_img_path,
                mode=mode,
                rpiboot_bin=rpiboot_bin,
                cache_path=effective_bl_cache,
                config_path=bootloader_config_path,
                sys_usb_root=sys_usb_root,
                rpiboot_timeout_s=rpiboot_timeout_s,
                rpiboot_runner=rpiboot_runner,
                python_runner=python_runner,
                progress_fn=_on_bl_notice,
                redactor=redactor,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                sudo_non_interactive=True,
                wait_for_replug=False,
                stop_check=lambda: hard_stop_event.is_set() or sigint_counts[0] >= 2,
                pre_flash_stop_check=lambda: hard_stop_event.is_set() or sigint_counts[0] >= 1,
                pre_extracted_payload=payload,
            )
            elapsed = max(outcome.seconds, monotonic() - t0)
            st_kind: Literal["written", "already_current"] = (
                "written" if outcome.status == "written" else "already_current"
            )
            rec = BootloaderBoardResult(
                usb_port=board.usb_port,
                serial_suffix=board.serial_suffix,
                status=st_kind,
                bootloader_date=outcome.date,
                bootloader_sha256=outcome.sha256,
                seconds=elapsed,
            )
            with state_lock:
                results.append(rec)
                finished_serials.add(skey)
            detail = (
                f"done (unplug): …{board.serial_suffix} ({outcome.date})"
                if st_kind == "written"
                else f"done (already current, unplug): …{board.serial_suffix} ({outcome.date})"
            )
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=f"…{board.serial_suffix}",
                step="done",
                percent=100,
                detail=detail,
                event_kind="finished",
                extra_json=rec.to_dict(),
            )
        except bootloader.BootloaderSudoRequiredError:
            active_sudo.mark_reauth_needed()
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=f"…{board.serial_suffix}",
                step="paused",
                percent=None,
                detail="sudo re-authentication required",
                event_kind="sudo_reauth",
            )
        except bootloader.BootloaderInterruptedError as exc:
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            if hard_stop_event.is_set() or sigint_counts[0] >= 1:
                display.update_slot(
                    slot=slot_lbl,
                    reader_id=board.usb_port,
                    station=f"…{board.serial_suffix}",
                    step="cancelled",
                    percent=None,
                    detail=reason,
                )
                return
            rec = BootloaderBoardResult(
                usb_port=board.usb_port,
                serial_suffix=board.serial_suffix,
                status="failed",
                seconds=max(0.0, monotonic() - t0),
                reason=reason,
            )
            with state_lock:
                results.append(rec)
                failed_ports_waiting_unplug[board.usb_port] = skey
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=f"…{board.serial_suffix}",
                step="failed",
                percent=None,
                detail=reason,
                event_kind="failed",
                extra_json=rec.to_dict(),
            )
        except BaseException as exc:
            reason = sanitize_terminal_text(redactor.redact(str(exc)))
            rec = BootloaderBoardResult(
                usb_port=board.usb_port,
                serial_suffix=board.serial_suffix,
                status="failed",
                seconds=max(0.0, monotonic() - t0),
                reason=reason,
            )
            with state_lock:
                results.append(rec)
                failed_ports_waiting_unplug[board.usb_port] = skey
            display.update_slot(
                slot=slot_lbl,
                reader_id=board.usb_port,
                station=f"…{board.serial_suffix}",
                step="failed",
                percent=None,
                detail=reason,
                event_kind="failed",
                extra_json=rec.to_dict(),
            )
        finally:
            with state_lock:
                active_serials.discard(skey)

    def _join_flash_threads(*, mock_timeout_s: float = 0.5) -> None:
        # When running real rpiboot subprocesses, wait within rpiboot's own timeout so a
        # running bootloader flash finishes and records in bootloaders.json before exit.
        join_s = (
            float(rpiboot_timeout_s) + 20.0
            if rpiboot_runner is run_clean_subprocess
            else mock_timeout_s
        )
        for thr in list(active_threads.values()):
            thr.join(timeout=join_s)

    interrupt_wait_deadline: float | None = None
    try:
        with shield_helper_subprocesses_from_sigint():
            while True:
                for skey, thr in list(active_threads.items()):
                    if not thr.is_alive():
                        thr.join()
                        del active_threads[skey]

                with state_lock:
                    done_ok = sum(1 for r in results if r.status in {"written", "already_current"})

                if budget.expired():
                    deadline_reached = True
                    display.emit_event(
                        {"event": "deadline", "max_wait_s": max_wait_s},
                        plain_message=(
                            f"Bootloader series time limit reached ({max_wait_s:.0f}s): stopping "
                            "running updates and ending series."
                        ),
                    )
                    hard_stop_event.set()
                    _join_flash_threads(mock_timeout_s=0.5)
                    break
                if budget.should_stop():
                    hard_stop_event.set()
                    _join_flash_threads(mock_timeout_s=0.5)
                    break

                if sigint_counts[0] >= 1:
                    if sigint_counts[0] >= 2 and not hard_announced:
                        hard_announced = True
                        display.emit_event(
                            {"event": "interrupt", "count": 2},
                            plain_message=(
                                "Second interrupt received: a running bootloader flash is never "
                                "cut off; waiting for running flash(es) to finish within their "
                                f"time limit (at most {rpiboot_timeout_s} s) before exiting. "
                                "Keep the board(s) connected."
                            ),
                        )
                    elif sigint_counts[0] == 1 and not soft_announced:
                        soft_announced = True
                        display.emit_event(
                            {"event": "interrupt", "count": 1},
                            plain_message=(
                                "Interrupt received: no new board will start; waiting for running "
                                "bootloader flash(es) to finish within their time limit (at "
                                f"most {rpiboot_timeout_s} s) before exiting. Keep the board(s) "
                                "connected."
                            ),
                        )
                    if not active_threads:
                        break
                    if interrupt_wait_deadline is None:
                        interrupt_wait_deadline = monotonic() + float(rpiboot_timeout_s) + 20.0
                    elif monotonic() >= interrupt_wait_deadline:
                        hard_stop_event.set()
                        _join_flash_threads(mock_timeout_s=0.5)
                        break
                    try:
                        budget.record_poll("flash_bootloaders_many")
                    except poll.PollCapExceededError:
                        hard_stop_event.set()
                        _join_flash_threads(mock_timeout_s=0.5)
                        raise
                    budget.sleep_and_track(
                        sleep_fn, poll_interval_s, active_workers=bool(active_threads)
                    )
                    continue
                # F5: exit before prompting for sudo re-auth once target count is done.
                if count is not None and done_ok >= count and not active_threads:
                    break

                if active_sudo.reauth_needed and not active_threads:
                    display.pause_for_prompt()
                    ok = active_sudo.reauthenticate()
                    display.resume_after_prompt()
                    if not ok:
                        sudo_reauth_failed = True
                        break

                try:
                    boards_now = bootloader.list_rpiboot_boards(sys_usb_root=sys_usb_root)
                except Exception as exc:
                    warn = sanitize_terminal_text(redactor.redact(str(exc)))
                    if warn != last_poll_warning:
                        last_poll_warning = warn
                        display.emit_event(
                            {"event": "poll_warning", "message": warn},
                            plain_message=(
                                f"USB poll warning (keeping running updates alive): {warn}"
                            ),
                        )
                    try:
                        budget.record_poll("flash_bootloaders_many")
                    except poll.PollCapExceededError:
                        hard_stop_event.set()
                        _join_flash_threads(mock_timeout_s=0.5)
                        raise
                    budget.sleep_and_track(
                        sleep_fn, poll_interval_s, active_workers=bool(active_threads)
                    )
                    continue
                last_poll_warning = None
                present_by_port = {b.usb_port: b.serial.strip().lower() for b in boards_now}
                with state_lock:
                    for port_k, bad_s in list(failed_ports_waiting_unplug.items()):
                        if present_by_port.get(port_k) != bad_s:
                            del failed_ports_waiting_unplug[port_k]

                started_any = False
                if (
                    sigint_counts[0] == 0
                    and not active_sudo.reauth_needed
                    and len(active_threads) < parallel
                    and (count is None or (done_ok + len(active_threads)) < count)
                ):
                    for board in boards_now:
                        if len(active_threads) >= parallel:
                            break
                        if count is not None and (done_ok + len(active_threads)) >= count:
                            break
                        skey = board.serial.strip().lower()
                        with state_lock:
                            if skey in finished_serials or skey in active_serials:
                                continue
                            if failed_ports_waiting_unplug.get(board.usb_port) == skey:
                                continue
                            active_serials.add(skey)
                        thr = threading.Thread(
                            target=_worker_flash,
                            args=(board,),
                            name=f"silvasonic-bl-{board.usb_port}",
                            daemon=True,
                        )
                        active_threads[skey] = thr
                        thr.start()
                        started_any = True

                if started_any or active_threads:
                    idle_polls = 0
                else:
                    idle_polls += 1
                    if stop_after_idle_polls is not None and idle_polls >= stop_after_idle_polls:
                        break

                try:
                    budget.record_poll("flash_bootloaders_many")
                except poll.PollCapExceededError:
                    hard_stop_event.set()
                    _join_flash_threads(mock_timeout_s=0.5)
                    raise
                budget.sleep_and_track(
                    sleep_fn, poll_interval_s, active_workers=bool(active_threads)
                )
    finally:
        active_sudo.stop_keepalive()
        _restore_sigint(prev_sigint, installed_sigint)

    total_recorded = bootloader.count_boards_with_bootloader(
        effective_bl_cache, sha256=expected_bl_sha
    )
    was_interrupted = sigint_counts[0] > 0
    failed_any = any(r.status == "failed" for r in results)
    done_ok_total = sum(1 for r in results if r.status in {"written", "already_current"})
    deadline_incomplete = deadline_reached and (count is None or done_ok_total < count)
    reauth_incomplete = sudo_reauth_failed and (count is None or done_ok_total < count)
    exit_code = (
        130
        if was_interrupted
        else (3 if (failed_any or deadline_incomplete or reauth_incomplete) else 0)
    )
    summary = BootloaderSeriesResult(
        bundle_release=verified.bundle_manifest.release,
        bootloader_date=expected_bl_date,
        bootloader_sha256=expected_bl_sha,
        boards=tuple(results),
        total_recorded_boards=total_recorded,
        interrupted=was_interrupted,
        exit_code=exit_code,
        deadline_reached=deadline_reached,
    )
    if json_mode:
        display.emit_event(summary.to_dict())
    else:
        flashed_n = sum(1 for b in results if b.status == "written")
        curr_n = sum(1 for b in results if b.status == "already_current")
        fail_n = sum(1 for b in results if b.status == "failed")
        display.emit_event(
            summary.to_dict(),
            plain_message=(
                f"Bootloader summary: {flashed_n} flashed, {curr_n} already current, "
                f"{fail_n} failed; {total_recorded} board(s) recorded for this bundle "
                f"({expected_bl_date})."
            ),
        )
    return summary
