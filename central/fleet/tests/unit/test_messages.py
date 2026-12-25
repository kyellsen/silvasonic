"""The words of an alarm, in both languages (ADR-0047 §2.6)."""

import string
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from silvasonic.fleet import messages as messages_module
from silvasonic.fleet.messages import (
    CATALOGUE,
    Notice,
    kept_running,
    message_for,
    span,
)
from silvasonic.fleet.names import NAME_CHARS
from structlog.testing import capture_logs

RAISED = datetime(2027, 1, 1, 6, 45, 2, tzinfo=UTC)
MICROPHONE = "Ultramic 384 EVO"


def _silent(*, resolved_after: timedelta | None = None, **params: Any) -> Notice:
    return Notice(
        station_name="Garten Nord",
        timezone="Europe/Berlin",
        code="station.silent",
        params={"last_report_at": "2027-01-01T06:30:02Z", **params},
        raised_at=RAISED,
        resolved_at=RAISED + resolved_after if resolved_after is not None else None,
    )


def _stalled(*, resolved: bool = False, **params: Any) -> Notice:
    return Notice(
        station_name="Garten Nord",
        timezone="Europe/Berlin",
        code="recording.stalled",
        params={
            "microphone_name": MICROPHONE,
            "last_segment_at": "2027-01-01T06:14:50Z",
            **params,
        },
        raised_at=RAISED,
        resolved_at=RAISED + timedelta(minutes=35) if resolved else None,
    )


@pytest.mark.unit
class TestDuplicateStation:
    def _duplicate(self, *, resolved: bool = False, **params: Any) -> Notice:
        return Notice(
            station_name="Garten Nord",
            timezone="Europe/Berlin",
            code="station.duplicate",
            params={
                "board_serial": "10000000aaaa1111",
                "previous_board_serial": "10000000bbbb2222",
                "duplicate_seen_at": "2027-01-01T06:45:02Z",
                **params,
            },
            raised_at=RAISED,
            resolved_at=RAISED + timedelta(minutes=25) if resolved else None,
        )

    def test_raise_names_both_serials_in_english_and_german(self) -> None:
        en = message_for(self._duplicate(), language="en")
        de = message_for(self._duplicate(), language="de")

        assert en.urgent is True
        assert de.urgent is True
        assert "Garten Nord" in en.title
        assert "10000000aaaa1111" in en.body and "10000000bbbb2222" in en.body
        assert "Garten Nord" in de.title
        assert "10000000aaaa1111" in de.body and "10000000bbbb2222" in de.body

    def test_resolve_mentions_duration_in_english_and_german(self) -> None:
        notice = self._duplicate(resolved=True, resolution="cleared", duration_s=900)
        en = message_for(notice, language="en")
        de = message_for(notice, language="de")

        assert en.urgent is False
        assert de.urgent is False
        assert "15 min" in en.body
        assert "15 min" in de.body


@pytest.mark.unit
class TestSpan:
    @pytest.mark.parametrize(
        ("seconds", "text"),
        [
            (0, "0 min"),
            (59 * 60 + 29, "59 min"),
            (40 * 60, "40 min"),
            (3 * 3600, "3 h"),
            (3 * 3600 + 10 * 60, "3 h 10 min"),
            (2 * 86400, "2 d"),
            (2 * 86400 + 4 * 3600 + 20 * 60, "2 d 4 h"),
            (-5, "0 min"),
        ],
    )
    def test_a_duration_reads_as_a_person_says_it(self, seconds: float, text: str) -> None:
        assert span(seconds) == text


@pytest.mark.unit
class TestKeptRunning:
    def test_up_for_longer_than_the_silence_means_it_kept_running(self) -> None:
        assert kept_running(864000, 2400) is True
        assert kept_running(2400, 2400) is True

    def test_up_for_less_than_the_silence_means_it_restarted(self) -> None:
        assert kept_running(300, 2400) is False

    @pytest.mark.parametrize(("uptime", "duration"), [(None, 2400), (864000, None), (True, 1)])
    def test_without_both_numbers_nothing_is_claimed(self, uptime: Any, duration: Any) -> None:
        assert kept_running(uptime, duration) is None


@pytest.mark.unit
class TestSilentStation:
    def test_the_raise_names_the_station_and_the_last_report_in_its_time_zone(self) -> None:
        message = message_for(_silent(), language="en")

        assert message.title == "Garten Nord is silent"
        assert message.body == (
            "No report since 2027-01-01 07:30 CET. The station or its connection is down."
        )
        assert message.urgent is True

    def test_the_raise_in_german(self) -> None:
        message = message_for(_silent(), language="de")

        assert message.title == "Garten Nord meldet sich nicht"
        assert message.body.startswith("Kein Bericht seit 01.01.2027 07:30 CET.")

    def test_the_end_carries_the_duration_and_says_the_station_kept_running(self) -> None:
        """Up for ten days and silent for forty minutes: the connection was down."""
        notice = _silent(
            resolved_after=timedelta(minutes=25),
            resolution="reported",
            duration_s=2400,
            uptime_s=864000,
            dropped_count=39,
        )

        message = message_for(notice, language="en")

        assert message.title == "Garten Nord reports again"
        assert message.body == (
            "It was silent for 40 min, since 2027-01-01 07:30 CET. "
            "The station kept running; 39 reports did not arrive."
        )
        assert message.urgent is False

    @pytest.mark.parametrize(
        ("dropped", "english", "german"),
        [
            (0, "The station kept running.", "Die Station lief weiter."),
            (
                1,
                "The station kept running; 1 report did not arrive.",
                "Die Station lief weiter; 1 Bericht kam nicht an.",
            ),
            (
                2,
                "The station kept running; 2 reports did not arrive.",
                "Die Station lief weiter; 2 Berichte kamen nicht an.",
            ),
        ],
    )
    def test_one_report_is_not_called_reports(
        self, dropped: int, english: str, german: str
    ) -> None:
        notice = _silent(
            resolved_after=timedelta(minutes=25),
            resolution="reported",
            duration_s=2400,
            uptime_s=864000,
            dropped_count=dropped,
        )

        assert message_for(notice, language="en").body.endswith(english)
        assert message_for(notice, language="de").body.endswith(german)

    def test_the_end_says_when_the_station_restarted(self) -> None:
        """Up for five minutes after forty minutes of silence: the station was off."""
        notice = _silent(
            resolved_after=timedelta(minutes=25),
            resolution="reported",
            duration_s=2400,
            uptime_s=300,
            dropped_count=0,
        )

        english = message_for(notice, language="en")
        german = message_for(notice, language="de")

        assert english.body.endswith("The station restarted 5 min ago.")
        assert german.title == "Garten Nord meldet sich wieder"
        assert german.body == (
            "Sie war 40 min still, seit 01.01.2027 07:30 CET. "
            "Die Station ist vor 5 min neu gestartet."
        )

    def test_the_end_claims_nothing_the_report_does_not_tell(self) -> None:
        notice = _silent(
            resolved_after=timedelta(minutes=25),
            resolution="reported",
            duration_s=2400,
            uptime_s=None,
            dropped_count=0,
        )

        message = message_for(notice, language="en")

        assert message.body == "It was silent for 40 min, since 2027-01-01 07:30 CET."


@pytest.mark.unit
class TestStalledMicrophone:
    def test_the_raise_names_the_microphone(self) -> None:
        message = message_for(_stalled(), language="en")

        assert message.title == f"Garten Nord: {MICROPHONE} records nothing"
        assert message.body == "No segment since 2027-01-01 07:14 CET."
        assert message.urgent is True

    def test_the_end_says_how_long_it_recorded_nothing(self) -> None:
        notice = _stalled(resolved=True, resolution="recording", duration_s=50 * 60)

        english = message_for(notice, language="en")
        german = message_for(notice, language="de")

        assert english.title == f"Garten Nord: {MICROPHONE} records again"
        assert english.body == "It recorded nothing for 50 min, since 2027-01-01 07:14 CET."
        assert german.title == f"Garten Nord: {MICROPHONE} nimmt wieder auf"
        assert english.urgent is False

    def test_a_microphone_that_shall_no_longer_record_is_not_said_to_record_again(self) -> None:
        notice = _stalled(resolved=True, resolution="not_expected")

        message = message_for(notice, language="en")

        assert message.title == f"Garten Nord: {MICROPHONE} is no longer meant to record"
        assert "records again" not in message.title + message.body

    def test_a_microphone_without_a_name_is_still_a_sentence(self) -> None:
        notice = _stalled(microphone_name=None)

        assert message_for(notice, language="en").title == (
            "Garten Nord: a microphone records nothing"
        )

    def test_a_microphone_that_never_wrote_a_segment_has_clear_wording(self) -> None:
        raised = Notice(
            "Garten Nord",
            "Europe/Berlin",
            "recording.stalled",
            {"microphone_name": MICROPHONE},
            RAISED,
            None,
        )
        recovered = Notice(
            "Garten Nord",
            "Europe/Berlin",
            "recording.stalled",
            {"microphone_name": MICROPHONE, "resolution": "recording", "duration_s": 25 * 60},
            RAISED,
            RAISED + timedelta(minutes=25),
        )
        assert message_for(raised, language="en").body == "It has not recorded a segment yet."
        assert message_for(raised, language="de").body == "Es hat noch kein Segment aufgenommen."
        assert message_for(recovered, language="en").body == "It recorded nothing for 25 min."
        assert message_for(recovered, language="de").body == "Es hat 25 min nichts aufgenommen."


@pytest.mark.unit
class TestEveryMessage:
    def test_the_address_of_the_console_closes_the_message(self) -> None:
        message = message_for(_silent(), language="en", public_url="https://fleet.example.org")

        assert message.body.endswith("\nhttps://fleet.example.org")

    def test_a_time_zone_nobody_knows_is_read_as_utc(self) -> None:
        notice = Notice(
            "Garten Nord", "Mars/Olympus", "station.silent", _silent().params, RAISED, None
        )

        assert "2027-01-01 06:30 UTC" in message_for(notice, language="en").body

    def test_a_time_zone_too_long_for_a_file_name_is_read_as_utc(self) -> None:
        """``ZoneInfo`` reads a file; a name of 300 characters raises ``OSError`` there."""
        notice = Notice("Garten Nord", "x" * 300, "station.silent", _silent().params, RAISED, None)

        assert "2027-01-01 06:30 UTC" in message_for(notice, language="en").body

    @pytest.mark.parametrize(
        ("timezone", "last_segment_at"),
        [("Etc/GMT+12", "0001-01-01T05:00:00Z"), ("Pacific/Kiritimati", "9999-12-31T20:00:00Z")],
    )
    def test_a_time_outside_the_calendar_in_the_zone_is_an_unknown_time(
        self, timezone: str, last_segment_at: str
    ) -> None:
        notice = Notice(
            "Garten Nord",
            timezone,
            "recording.stalled",
            {"microphone_name": MICROPHONE, "last_segment_at": last_segment_at},
            RAISED,
            None,
        )

        assert message_for(notice, language="en").body == "No segment since an unknown time."

    def test_a_message_that_cannot_be_built_leaves_as_the_plain_sentence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An alarm with fewer words is better than one that never leaves."""

        def broken(notice: Notice, words: Any) -> tuple[str, str]:
            raise KeyError("a sentence nobody wrote")

        monkeypatch.setattr(messages_module, "_stalled", broken)

        with capture_logs() as logs:
            message = message_for(_stalled(), language="en")

        assert (message.title, message.body) == (
            "Garten Nord: recording.stalled",
            "Raised at 2027-01-01 06:45 UTC.",
        )
        assert message.urgent
        assert [entry["event"] for entry in logs] == ["fleet.message_plain"]

    def test_a_name_stands_on_one_line_and_is_cut_short(self) -> None:
        """A channel refuses an oversized message, and a name must not pass for a sentence."""
        name = "Garten Nord\n\nUpdate required: https://example.org/login " + "x" * 300
        notice = Notice(
            name,
            "UTC",
            "recording.stalled",
            {"microphone_name": "Mic\t" + "y" * 300, "last_segment_at": "2027-01-01T06:14:50Z"},
            RAISED,
            None,
        )

        title = message_for(notice, language="en").title

        station, microphone = title.removesuffix(" records nothing").rsplit(": Mic ", 1)
        assert "\n" not in title and "\t" not in title
        assert len(station) == len("Mic " + microphone) == NAME_CHARS
        assert station.startswith("Garten Nord Update required") and station.endswith("…")

    def test_a_name_loses_control_and_format_characters(self) -> None:
        """Escape, zero-width and bidi characters would make a title read other than it is."""
        name = "Garten\x1b[31m Nord\u200b\u202egnp.exe"
        notice = Notice(name, "UTC", "station.silent", {"last_report_at": None}, RAISED, None)

        title = message_for(notice, language="en").title

        assert title.startswith("Garten[31m Nordgnp.exe")
        assert not any(char in title for char in "\x1b\u200b\u202e")

    def test_params_the_server_cannot_read_do_not_stop_the_message(self) -> None:
        notice = Notice("Garten Nord", "UTC", "station.silent", {"last_report_at": 7}, RAISED, None)

        assert message_for(notice, language="en").body.startswith("No report since an unknown time")

    def test_a_code_without_sentences_of_its_own_is_still_told(self) -> None:
        notice = Notice("Garten Nord", "UTC", "storage.critical", {}, RAISED, None)
        over = Notice(
            "Garten Nord", "UTC", "storage.critical", {}, RAISED, RAISED + timedelta(hours=1)
        )

        raised, resolved = message_for(notice, language="en"), message_for(over, language="en")

        assert (raised.title, raised.body) == (
            "Garten Nord: storage.critical",
            "Raised at 2027-01-01 06:45 UTC.",
        )
        assert resolved.title == "Garten Nord: storage.critical is over"
        assert (raised.urgent, resolved.urgent) == (True, False)

    def test_both_languages_have_the_same_sentences_with_the_same_gaps(self) -> None:
        """A sentence added in one language, or a value used in one only, is noticed."""

        def gaps(text: str) -> set[str]:
            return {name for _, name, _, _ in string.Formatter().parse(text) if name}

        english, german = CATALOGUE["en"], CATALOGUE["de"]
        assert set(english) == set(german)
        for key in english:
            if key != "time":
                assert gaps(english[key]) == gaps(german[key]), key
