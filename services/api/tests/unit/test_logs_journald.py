"""Unit tests for the journald ``LogHub`` backend (ADR-0042 §2.5, §2.10, S7-1).

Covers:
- All 9 allowlisted Silvasonic systemd units including templated Recorder units.
- Strict rejection of non-Silvasonic and malformed units, trusting only ``_SYSTEMD_UNIT``.
- Structlog JSON, Rust Recorder JSON, raw tracebacks, console dev lines, and syslog
  ``PRIORITY`` mapping.
- Secret redaction, ANSI/control/bidi stripping, and truncation identical to Redis mode.
- Journald JSON edge cases: byte-array non-UTF-8 ``MESSAGE``, ``null`` fields,
  repeated-field arrays, oversized payloads, and bounded streaming line reading.
- Fixed ``journalctl`` argument vector, minimal child environment, and binary validation.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
import structlog
from silvasonic.api.logs import (
    MAX_EXCEPTION_CHARS,
    MAX_FIELD_CHARS,
    MAX_FIELD_DEPTH,
    MAX_FIELD_ENTRIES,
    MAX_MESSAGE_CHARS,
    MAX_PAYLOAD_BYTES,
    LogFilter,
    TooManyStreamsError,
)
from silvasonic.api.logs_journald import (
    ALLOWED_UNIT_ARGS,
    CHILD_ENV,
    JournaldLogHub,
    _BoundedLineReader,
    _extract_permission_hint,
    journalctl_args,
    journalctl_probe_args,
    map_unit,
    parse_journal_entry,
    validate_journalctl_bin,
)
from silvasonic.core.schemas import api as v1

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
REALTIME_US = str(int(datetime(2026, 12, 12, 9, 59, 50, tzinfo=UTC).timestamp() * 1_000_000))


def journal_line(
    message: Any = "service started",
    *,
    unit: Any = "silvasonic-api.service",
    priority: Any = "6",
    realtime_ts: Any = REALTIME_US,
    **extra: Any,
) -> str:
    """Build one ``journalctl --output=json`` line."""
    doc: dict[str, Any] = {}
    if unit is not None:
        doc["_SYSTEMD_UNIT"] = unit
    if message is not ...:
        doc["MESSAGE"] = message
    if priority is not ...:
        doc["PRIORITY"] = priority
    if realtime_ts is not ...:
        doc["__REALTIME_TIMESTAMP"] = realtime_ts
    doc.update(extra)
    return json.dumps(doc)


def must_parse(raw: str | bytes) -> v1.LogLine:
    """Parse *raw* as a journald entry and assert it produces a ``LogLine``."""
    line = parse_journal_entry(raw, NOW)
    assert line is not None
    return line


@pytest.mark.unit
class TestJournaldUnitMapping:
    """Allowlisted unit mapping and strict ``_SYSTEMD_UNIT`` origin trust."""

    @pytest.mark.parametrize(
        ("unit", "service", "instance_id", "component_id"),
        [
            ("silvasonic-controller.service", "controller", "controller", "controller"),
            ("silvasonic-processor.service", "processor", "processor", "processor"),
            ("silvasonic-api.service", "api", "api", "api"),
            ("silvasonic-birdnet.service", "birdnet", "birdnet", "birdnet"),
            ("silvasonic-bats.service", "bats", "bats", "bats"),
            ("silvasonic-fleet-agent.service", "fleet-agent", "fleet-agent", "fleet-agent"),
            (
                "silvasonic-network-helper.service",
                "network-helper",
                "network-helper",
                "network-helper",
            ),
            (
                "silvasonic-database-migrate.service",
                "database-migrate",
                "database-migrate",
                "database-migrate",
            ),
            (
                "silvasonic-recorder@0869-0389-TEST0001.service",
                "recorder",
                "0869-0389-TEST0001",
                "recorder:0869-0389-TEST0001",
            ),
            (
                "silvasonic-recorder@19f7-0003-port1-3.2.service",
                "recorder",
                "19f7-0003-port1-3.2",
                "recorder:19f7-0003-port1-3.2",
            ),
        ],
    )
    def test_all_nine_allowlisted_units_map_to_expected_component_ids(
        self,
        unit: str,
        service: str,
        instance_id: str,
        component_id: str,
    ) -> None:
        assert map_unit(unit) == (service, instance_id)
        line = must_parse(journal_line("ready", unit=unit))
        assert line.component_id == component_id
        assert line.fields["service"] == service
        assert line.fields["instance_id"] == instance_id
        if service == "recorder":
            assert LogFilter(components=("recorder",)).matches(line)
            assert LogFilter(components=(component_id,)).matches(line)
            assert not LogFilter(components=("recorder:other",)).matches(line)

    @pytest.mark.parametrize(
        "unit",
        [
            "sshd.service",
            "caddy.service",
            "systemd-journald.service",
            "silvasonic-unknown.service",
            "silvasonic-evil.service",
            "silvasonic-recorder.service",
            "silvasonic-recorder@.service",
            "silvasonic-recorder@../escape.service",
            "silvasonic-recorder@bad/slash.service",
            "silvasonic-recorder@bad:colon.service",
            "silvasonic-controller@extra.service",
            "",
        ],
    )
    def test_non_silvasonic_and_invalid_units_are_dropped(self, unit: str) -> None:
        assert map_unit(unit) is None
        raw = journal_line("host secret", unit=unit)
        assert parse_journal_entry(raw, NOW) is None

        hub = JournaldLogHub(clock=lambda: NOW)
        assert hub.accept(raw) is None
        assert hub.rejected == 1

    def test_origin_trusts_only_leading_underscore_systemd_unit(self) -> None:
        """MESSAGE or untrusted fields claiming another component stay attributed to unit."""
        spoofed_msg = json.dumps(
            {
                "event": "claimed.other",
                "level": "warning",
                "service": "controller",
                "instance_id": "controller",
                "component_id": "controller",
            }
        )
        raw = journal_line(
            spoofed_msg,
            unit="silvasonic-bats.service",
            UNIT="silvasonic-controller.service",
            USER_UNIT="silvasonic-api.service",
            SYSLOG_IDENTIFIER="silvasonic-controller",
        )
        line = must_parse(raw)
        assert line.component_id == "bats"
        assert line.fields["service"] == "bats"
        assert line.fields["instance_id"] == "bats"
        assert line.level == "warning"
        assert line.message == "claimed.other"

        # Missing _SYSTEMD_UNIT with untrusted UNIT must be dropped.
        assert (
            parse_journal_entry(
                journal_line("no origin", unit=None, UNIT="silvasonic-api.service"), NOW
            )
            is None
        )
        # Ambiguous list or non-string _SYSTEMD_UNIT must be dropped.
        assert (
            parse_journal_entry(
                journal_line("list origin", unit=["silvasonic-api.service", "sshd.service"]),
                NOW,
            )
            is None
        )
        assert (
            parse_journal_entry(journal_line("null origin", _SYSTEMD_UNIT=None, unit=None), NOW)
            is None
        )

    def test_systemd_manager_messages_for_allowlisted_units_are_shown_without_rejects(
        self,
    ) -> None:
        """PID 1 init.scope messages about allowlisted units attribute to that unit (L2)."""
        hub = JournaldLogHub(clock=lambda: NOW)
        with structlog.testing.capture_logs() as logged:
            rec_entry = hub.accept(
                journal_line(
                    "Started silvasonic-recorder@0869-0389-TEST0001.service - Silvasonic Recorder.",
                    unit="init.scope",
                    _PID="1",
                    UNIT="silvasonic-recorder@0869-0389-TEST0001.service",
                    priority="6",
                    __CURSOR="s=mgr;i=1",
                )
            )
            api_entry = hub.accept(
                journal_line(
                    "Main process exited, code=exited, status=1/FAILURE",
                    unit="init.scope",
                    _PID="1",
                    UNIT="silvasonic-api.service",
                    priority="4",
                    __CURSOR="s=mgr;i=2",
                )
            )
        assert rec_entry is not None
        assert rec_entry.line.component_id == "recorder:0869-0389-TEST0001"
        assert rec_entry.line.fields["service"] == "recorder"
        assert rec_entry.line.fields["instance_id"] == "0869-0389-TEST0001"
        assert rec_entry.line.level == "info"

        assert api_entry is not None
        assert api_entry.line.component_id == "api"
        assert api_entry.line.level == "warning"

        assert hub.rejected == 0
        assert not [e for e in logged if e.get("event") == "api.log_lines_rejected"]

    def test_forged_manager_or_cross_unit_attribution_is_refused(self) -> None:
        """Non-PID-1 init.scope, foreign UNIT, or cross-unit UNIT= cannot forge origin (L2)."""
        # Our unit setting UNIT= of another unit MUST keep its own _SYSTEMD_UNIT attribution.
        cross = must_parse(
            journal_line(
                "forged claim",
                unit="silvasonic-bats.service",
                _PID="4321",
                UNIT="silvasonic-controller.service",
            )
        )
        assert cross.component_id == "bats"
        assert cross.fields["service"] == "bats"

        # Non-PID-1 process under init.scope cannot attribute to an allowlisted unit.
        assert (
            parse_journal_entry(
                journal_line(
                    "spoofed pid",
                    unit="init.scope",
                    _PID="999",
                    UNIT="silvasonic-api.service",
                ),
                NOW,
            )
            is None
        )
        assert (
            parse_journal_entry(
                journal_line(
                    "missing pid",
                    unit="init.scope",
                    UNIT="silvasonic-api.service",
                ),
                NOW,
            )
            is None
        )
        # PID 1 init.scope about a non-Silvasonic unit is still rejected.
        assert (
            parse_journal_entry(
                journal_line(
                    "Started sshd.service",
                    unit="init.scope",
                    _PID="1",
                    UNIT="sshd.service",
                ),
                NOW,
            )
            is None
        )


@pytest.mark.unit
class TestJournaldMessageParsing:
    """Structlog JSON, Rust JSON, console lines, raw tracebacks, and syslog priorities."""

    def test_structlog_json_message(self) -> None:
        payload = json.dumps(
            {
                "event": "api.ready",
                "level": "warning",
                "timestamp": "2026-12-12T10:59:58+01:00",
                "logger": "silvasonic.api.app",
                "exc_info": "ValueError: bad input",
                "stack_info": "Stack frame",
                "port": 8000,
                "writes_enabled": False,
            }
        )
        line = must_parse(journal_line(payload, unit="silvasonic-api.service"))
        assert line.component_id == "api"
        assert line.level == "warning"
        assert line.time == datetime(2026, 12, 12, 9, 59, 58, tzinfo=UTC)
        assert line.message == "api.ready"
        assert line.fields["logger"] == "silvasonic.api.app"
        assert line.fields["exc_info"] == "ValueError: bad input"
        assert line.fields["stack_info"] == "Stack frame"
        assert line.fields["port"] == 8000
        assert line.fields["writes_enabled"] is False
        assert "raw" not in line.fields

    def test_rust_recorder_json_message(self) -> None:
        """Rust Recorder JSON lines (crates/silvasonic-recorder/src/logging.rs) parse cleanly."""
        rust_line = json.dumps(
            {
                "timestamp": "2025-12-09T20:00:00.000123Z",
                "level": "info",
                "event": "segment.promoted",
                "stream": "raw",
                "total": 3,
            }
        )
        line = must_parse(
            journal_line(
                rust_line,
                unit="silvasonic-recorder@0869-0389-TEST0001.service",
            )
        )
        assert line.component_id == "recorder:0869-0389-TEST0001"
        assert line.level == "info"
        assert line.time == datetime(2025, 12, 9, 20, 0, 0, 123, tzinfo=UTC)
        assert line.message == "segment.promoted"
        assert line.fields["stream"] == "raw"
        assert line.fields["total"] == 3
        assert line.fields["service"] == "recorder"
        assert line.fields["instance_id"] == "0869-0389-TEST0001"

    def test_json_message_key_numeric_level_and_timestamp_fallback(self) -> None:
        msg = json.dumps({"message": "custom json", "level": 30, "extra_num": 7})
        line = must_parse(journal_line(msg, unit="silvasonic-processor.service"))
        assert line.message == "custom json"
        assert line.level == "info"
        assert line.fields["level"] == "30"
        assert line.fields["extra_num"] == 7
        assert line.time == datetime(2026, 12, 12, 9, 59, 50, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("priority", "expected"),
        [
            ("0", "critical"),
            ("1", "critical"),
            ("2", "critical"),
            ("3", "error"),
            ("4", "warning"),
            ("5", "info"),
            ("6", "info"),
            ("7", "debug"),
            (None, "info"),
            ("99", "info"),
            ("not-a-number", "info"),
        ],
    )
    def test_raw_traceback_and_syslog_priority_mapping(
        self, priority: Any, expected: v1.LogLevel
    ) -> None:
        line = must_parse(
            journal_line(
                "Traceback (most recent call last):",
                unit="silvasonic-birdnet.service",
                priority=priority,
            )
        )
        assert line.component_id == "birdnet"
        assert line.level == expected
        assert line.message == "Traceback (most recent call last):"
        assert line.fields["raw"] is True
        assert line.time == datetime(2026, 12, 12, 9, 59, 50, tzinfo=UTC)

    def test_console_renderer_raw_line_extracts_level(self) -> None:
        line = must_parse(
            journal_line(
                "10:01:58 [error    ] birdnet.inference_failed code=1",
                unit="silvasonic-birdnet.service",
                priority="6",
            )
        )
        assert line.level == "error"
        assert line.message == "birdnet.inference_failed code=1"
        assert line.fields["raw"] is True

    def test_json_non_object_scalar_becomes_raw_line(self) -> None:
        line = must_parse(journal_line("[1, 2, 3]", priority="4"))
        assert line.level == "warning"
        assert line.message == "[1, 2, 3]"
        assert line.fields["raw"] is True


@pytest.mark.unit
class TestJournaldSanitization:
    """Secret redaction, control/bidi stripping, and size bounds match Redis mode."""

    def test_secret_masking_in_raw_and_json_lines(self) -> None:
        cases = {
            "postgres://u:p@ss@h/db": "postgres://***@h/db",
            "clone https://TOKEN123@github.com/x": "clone https://***@github.com/x",
            "login password=hunter2 user=demo": "login password=*** user=demo",
            "Authorization: Bearer eyJhbGciOi.x.y": "Authorization: ***",
            "sent bearer abcdefgh12345678": "sent bearer ***",
            "stored enc:QUJDREVGRw== ok": "stored enc:*** ok",
        }
        for raw_msg, expected in cases.items():
            line = must_parse(journal_line(raw_msg))
            assert line.message == expected, raw_msg

        json_msg = json.dumps(
            {
                "event": "auth failed bearer abcdefgh12345678",
                "level": "error",
                "password": "my-raw-password",
                "nested": {
                    "api_key": "secret-key-val",
                    "url": "redis://user:s3cret@redis:6379/0",
                    "enc_note": "value enc:QUJDREVGRw==",
                },
            }
        )
        line = must_parse(journal_line(json_msg))
        assert line.message == "auth failed bearer ***"
        assert line.fields["password"] == "***"
        assert line.fields["nested"]["api_key"] == "***"
        assert line.fields["nested"]["url"] == "redis://***@redis:6379/0"
        assert line.fields["nested"]["enc_note"] == "value enc:***"
        dumped = line.model_dump_json()
        for leak in ("my-raw-password", "secret-key-val", "s3cret", "abcdefgh12345678", "QUJDREV"):
            assert leak not in dumped

    def test_ansi_control_and_bidi_stripping(self) -> None:
        raw_msg = (
            "\x1b[31mred\x1b[0m\x07 \x9b31m\u202eevil\u202c \u2066iso\u2069 zero\u200bwidth\ufeff"
        )
        line = must_parse(journal_line(raw_msg))
        assert line.message == "red 31mevil iso zerowidth"

        json_msg = json.dumps(
            {
                "event": "clean",
                "level": "info",
                "\x1b[31mnote": "a\x00b\u202e" + "x" * (MAX_FIELD_CHARS + 200),
            }
        )
        jline = must_parse(journal_line(json_msg))
        assert jline.fields["note"].startswith("ab")
        assert len(jline.fields["note"]) == MAX_FIELD_CHARS
        assert jline.fields["note"].endswith("…")

    def test_message_truncation_and_field_depth_entry_and_exception_bounds(self) -> None:
        long_line = must_parse(journal_line("x" * (MAX_MESSAGE_CHARS + 100)))
        assert len(long_line.message) == MAX_MESSAGE_CHARS
        assert long_line.message.endswith("…")
        assert long_line.fields["truncated"] is True

        deep: Any = "leaf"
        for _ in range(MAX_FIELD_DEPTH + 3):
            deep = {"d": deep}
        frame = "File x.py, line 1\n" * 600
        jline = must_parse(
            journal_line(
                json.dumps(
                    {
                        "event": "boom",
                        "level": "error",
                        "deep": deep,
                        "many": list(range(MAX_FIELD_ENTRIES + 20)),
                        "exception": [{"frames": frame}],
                    }
                )
            )
        )
        node = jline.fields["deep"]
        for _ in range(MAX_FIELD_DEPTH - 1):
            node = node["d"]
        assert isinstance(node, str)
        assert len(jline.fields["many"]) == MAX_FIELD_ENTRIES + 1
        assert MAX_FIELD_CHARS < len(jline.fields["exception"][0]["frames"]) <= MAX_EXCEPTION_CHARS


@pytest.mark.unit
class TestJournaldProtocolEdgeCases:
    """Journald JSON edge cases required by Chief addendum #2 and R1(e)."""

    def test_non_utf8_byte_array_message_decoded_with_replacement(self) -> None:
        """Non-UTF-8 MESSAGE emitted as a JSON byte array decodes with U+FFFD replacement."""
        line = must_parse(journal_line([104, 101, 108, 108, 111, 32, 255, 254], priority="4"))
        assert line.message == "hello \ufffd\ufffd"
        assert line.level == "warning"
        assert line.fields["raw"] is True

        # Valid UTF-8 JSON wrapped as a byte array with invalid UTF-8 bytes inside a value.
        raw_bytes = list(b'{"event":"sensor ","level":"warning","raw_tag":"\xff"}')
        jline = must_parse(journal_line(raw_bytes))
        assert jline.message == "sensor"
        assert jline.level == "warning"
        assert jline.fields["raw_tag"] == "\ufffd"

    def test_null_message_is_rejected_while_null_aux_fields_fall_back(self) -> None:
        """A ``null`` MESSAGE (too large for journald JSON) is counted in rejected."""
        hub = JournaldLogHub(clock=lambda: NOW)
        assert hub.accept(journal_line(None)) is None
        assert hub.rejected == 1

        # Null PRIORITY and __REALTIME_TIMESTAMP survive with defaults.
        entry = hub.accept(journal_line("still ok", priority=None, realtime_ts=None))
        assert entry is not None
        assert entry.line.message == "still ok"
        assert entry.line.level == "info"
        assert entry.line.time == NOW
        assert hub.rejected == 1

    def test_repeated_field_arrays_survive_without_raising(self) -> None:
        """Repeated journald fields emitted as JSON arrays never raise or stall."""
        line = must_parse(
            journal_line(
                ["first line", "second line"],
                priority=["3", "6"],
                realtime_ts=[REALTIME_US, "1765000000000000"],
            )
        )
        assert line.message == "first line\nsecond line"
        assert line.level == "error"
        assert line.time == datetime(2026, 12, 12, 9, 59, 50, tzinfo=UTC)

        # Mixed string + byte-array repeated MESSAGE.
        mixed = must_parse(journal_line(["ok", [65, 255]]))
        assert mixed.message == "ok\nA\ufffd"

        # Repeated MESSAGE containing only null or invalid elements is rejected.
        hub = JournaldLogHub(clock=lambda: NOW)
        for bad_message in ([None, None], [{"bad": 1}], [256], [-1], [True], 12345, {"k": "v"}):
            assert hub.accept(journal_line(bad_message)) is None
        assert hub.rejected == 7

    def test_oversized_and_malformed_lines_counted_in_rejected_without_breaking_stream(
        self,
    ) -> None:
        hub = JournaldLogHub(clock=lambda: NOW)
        assert hub.accept("{not json") is None
        assert hub.accept("[1, 2, 3]") is None
        assert hub.accept("") is None
        assert hub.accept(journal_line("x" * MAX_PAYLOAD_BYTES)) is None
        assert hub.rejected == 4

        ok = hub.accept(journal_line("recovered"))
        assert ok is not None
        assert ok.line.message == "recovered"
        assert hub.rejected == 4

    async def test_bounded_line_reader_drains_oversized_line_and_reads_next(self) -> None:
        """A line exceeding MAX_PAYLOAD_BYTES is drained without raising and next line parses."""
        stream = asyncio.StreamReader()
        first = journal_line("before").encode() + b"\n"
        huge = b'{"_SYSTEMD_UNIT":"silvasonic-api.service","MESSAGE":"' + (b"a" * 90_000) + b'"}\n'
        second = journal_line("after").encode() + b"\n"
        stream.feed_data(first + huge + second)
        stream.feed_eof()

        reader = _BoundedLineReader(stream, max_bytes=MAX_PAYLOAD_BYTES)
        item1 = await reader.read_line()
        item2 = await reader.read_line()
        item3 = await reader.read_line()
        item4 = await reader.read_line()

        assert item1 is not None and item1[2] is False
        assert must_parse(item1[0]).message == "before"
        assert item2 is not None and item2[2] is True and item2[1] > MAX_PAYLOAD_BYTES
        assert item3 is not None and item3[2] is False
        assert must_parse(item3[0]).message == "after"
        assert item4 is None


@pytest.mark.unit
class TestJournaldCommandAndHubGuards:
    """Fixed argv vector, minimal env, binary validation, and bounded hub limits."""

    def test_journalctl_args_use_exact_allowlist_and_fixed_flags(self) -> None:
        argv = journalctl_args(500)
        assert argv[:5] == ("--output=json", "--follow", "-n", "500", "--no-pager")
        unit_pairs = list(zip(argv[5::2], argv[6::2], strict=True))
        assert all(flag == "-u" for flag, _ in unit_pairs)
        assert tuple(unit for _, unit in unit_pairs) == ALLOWED_UNIT_ARGS
        assert len(ALLOWED_UNIT_ARGS) == 9
        assert "silvasonic-recorder@*.service" in ALLOWED_UNIT_ARGS

        resumed = journalctl_args(500, after_cursor="s=abc;i=42")
        assert resumed[:4] == (
            "--output=json",
            "--follow",
            "--after-cursor=s=abc;i=42",
            "--no-pager",
        )
        assert "-n" not in resumed
        assert tuple(resumed[5::2]) == ALLOWED_UNIT_ARGS

        probe = journalctl_probe_args()
        assert probe[:4] == ("--output=json", "-n", "1", "--no-pager")
        assert "--follow" not in probe
        assert tuple(probe[5::2]) == ALLOWED_UNIT_ARGS

    def test_cursor_tracking_deduplication_and_spawn_args_fallback(self) -> None:
        """Duplicate __CURSOR entries are skipped silently and restart args resume cleanly (L1)."""
        hub = JournaldLogHub(capacity=5, clock=lambda: NOW)
        hub._available = True
        assert hub._spawn_args()[:5] == ("--output=json", "--follow", "-n", "5", "--no-pager")

        stream = hub.open_stream(LogFilter())
        first = hub.accept(journal_line("one", __CURSOR="s=1;i=1"))
        second = hub.accept(journal_line("two", __CURSOR="s=1;i=2"))
        assert first is not None and second is not None
        assert hub._spawn_args()[:4] == (
            "--output=json",
            "--follow",
            "--after-cursor=s=1;i=2",
            "--no-pager",
        )

        # Replaying seen cursors must not duplicate buffer entries, emit to streams,
        # increment rejected, or roll _last_cursor backwards.
        assert hub.accept(journal_line("one", __CURSOR="s=1;i=1")) is None
        assert hub.accept(journal_line("two", __CURSOR="s=1;i=2")) is None
        assert hub.rejected == 0
        assert [e.line.message for e in hub.recent()] == ["one", "two"]
        assert hub._spawn_args()[2] == "--after-cursor=s=1;i=2"
        assert stream.queue.qsize() == 2

        # A deliberately skipped entry (e.g. null MESSAGE) with a new cursor also advances
        # _last_cursor so a restarted journalctl does not re-read it.
        assert hub.accept(journal_line(None, __CURSOR="s=1;i=3")) is None
        assert hub._spawn_args()[2] == "--after-cursor=s=1;i=3"
        stream.close()

        # Without any cursor yet, a non-empty buffer falls back to -n 0 on restart.
        cursorless = JournaldLogHub(capacity=5, clock=lambda: NOW)
        assert cursorless.accept(journal_line("no-cursor")) is not None
        assert cursorless._spawn_args()[:5] == (
            "--output=json",
            "--follow",
            "-n",
            "0",
            "--no-pager",
        )

    @pytest.mark.parametrize(
        ("stderr_text", "expected_match"),
        [
            (
                "Hint: You are currently not seeing messages from other users and the system.\n"
                "      Users in groups 'adm', 'systemd-journal' can see all messages.\n",
                "not seeing messages from other users",
            ),
            (
                "No journal files were opened due to insufficient permissions.\n",
                "insufficient permissions",
            ),
            (
                "Failed to open system journal: Permission denied\n",
                "Permission denied",
            ),
            ("Journal file /var/log/journal/x is truncated, ignoring file.\n", None),
        ],
    )
    def test_extract_permission_hint_detects_systemd_notices(
        self, stderr_text: str, expected_match: str | None
    ) -> None:
        hint = _extract_permission_hint(stderr_text)
        if expected_match is None:
            assert hint is None
        else:
            assert hint is not None
            assert expected_match.lower() in hint.lower()

    @pytest.mark.parametrize(
        "valid",
        ["journalctl", "/usr/bin/journalctl", "/opt/silvasonic/bin/fake-journalctl"],
    )
    def test_validate_journalctl_bin_accepts_absolute_or_bare_name(self, valid: str) -> None:
        assert validate_journalctl_bin(valid) == valid

    @pytest.mark.parametrize(
        "invalid",
        [
            "",
            "   ",
            ".",
            "..",
            "./journalctl",
            "../journalctl",
            "bin/journalctl",
            "journalctl --follow",
            "bad\x00bin",
        ],
    )
    def test_validate_journalctl_bin_rejects_relative_or_unsafe_values(self, invalid: str) -> None:
        with pytest.raises(ValueError, match="SILVASONIC_JOURNALCTL_BIN"):
            validate_journalctl_bin(invalid)

    def test_child_env_is_minimal(self) -> None:
        for key in CHILD_ENV:
            assert not key.startswith(("SILVASONIC_", "LD_"))
            assert key not in ("NOTIFY_SOCKET", "CREDENTIALS_DIRECTORY", "PYTHONPATH")

    def test_ring_buffer_byte_cap_and_stream_limit(self) -> None:
        hub = JournaldLogHub(capacity=3, max_bytes=400, max_streams=1, clock=lambda: NOW)
        for i in range(5):
            assert hub.accept(journal_line(f"m{i} " + "z" * 100)) is not None
        assert len(hub._lines) <= 3
        assert hub._bytes <= 400
        assert hub._lines[-1].line.message.startswith("m4 ")

        hub._available = True
        first = hub.open_stream(LogFilter())
        with pytest.raises(TooManyStreamsError):
            hub.open_stream(LogFilter())
        first.close()
        assert hub.stream_count == 0
