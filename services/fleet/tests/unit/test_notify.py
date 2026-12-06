"""The channels: configured as URLs, never logged with their secrets."""

import asyncio
from typing import Any

import apprise
import pytest
from silvasonic.fleet import notify as notify_module
from silvasonic.fleet.messages import Message
from silvasonic.fleet.notify import (
    AppriseNotifier,
    ChannelsRestingError,
    LogNotifier,
    NotifyError,
    notifier_from,
    scheme_of,
    split_urls,
)
from structlog.testing import capture_logs

RAISED = Message(title="Garten Nord is silent", body="No report since 07:30.", urgent=True)
OVER = Message(title="Garten Nord reports again", body="It was silent for 40 min.", urgent=False)

NTFY = "ntfys://tk_s3cr3t@ntfy.example.org/silvasonic"
MAIL = "mailtos://fleet:p4ssw0rd@example.org?to=someone@example.org"


class _Channel:
    """Stands in for one Apprise channel."""

    def __init__(self, takes: bool) -> None:
        self.takes = takes
        self.calls: list[dict[str, Any]] = []

    async def async_notify(self, **message: Any) -> bool:
        self.calls.append(message)
        return self.takes


class _SilentChannel(_Channel):
    """A channel behind a network that never answers."""

    async def async_notify(self, **message: Any) -> bool:
        self.calls.append(message)
        await asyncio.sleep(3600)
        return True


class _BrokenChannel(_Channel):
    """A channel whose plugin raises."""

    async def async_notify(self, **message: Any) -> bool:
        raise OSError("Name or service not known")


class _AnsweringOnceTheOtherWasAsked(_Channel):
    """A channel that answers only once another channel has been asked."""

    def __init__(self, other: _Channel) -> None:
        """Wait for ``other``."""
        super().__init__(takes=True)
        self.other = other

    async def async_notify(self, **message: Any) -> bool:
        self.calls.append(message)
        while not self.other.calls:
            await asyncio.sleep(0.001)
        return True


class _Monotonic:
    """A monotonic clock the test moves."""

    def __init__(self) -> None:
        """At zero."""
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _notifier(
    monkeypatch: pytest.MonkeyPatch, *channels: _Channel, monotonic: _Monotonic | None = None
) -> AppriseNotifier:
    notifier = AppriseNotifier([], monotonic=monotonic or _Monotonic())
    named = [(f"{position}:test", channel) for position, channel in enumerate(channels, start=1)]
    monkeypatch.setattr(notifier, "_channels", named)
    return notifier


@pytest.mark.unit
class TestConfiguration:
    def test_urls_are_separated_by_spaces_or_line_breaks(self) -> None:
        assert split_urls(f"  {NTFY}\n{MAIL}  ") == [NTFY, MAIL]
        assert split_urls("") == []

    def test_a_comma_belongs_to_its_url(self) -> None:
        both = "mailtos://u:p@example.org?to=a@example.org,b@example.org"
        assert split_urls(both) == [both]

    def test_only_the_scheme_of_a_url_may_be_logged(self) -> None:
        assert scheme_of(NTFY) == "ntfys"
        assert scheme_of("MAILTOS://u:p@example.org") == "mailtos"
        assert scheme_of("no url at all") == "?"

    def test_without_a_url_messages_go_to_the_log(self) -> None:
        assert isinstance(notifier_from(""), LogNotifier)
        assert isinstance(notifier_from("  \n "), LogNotifier)

    def test_each_url_is_a_channel_named_by_position_and_scheme(self) -> None:
        notifier = notifier_from(f"{NTFY} {MAIL}")

        assert isinstance(notifier, AppriseNotifier)
        assert notifier.channels == ["1:ntfys", "2:mailtos"]

    def test_a_url_that_names_no_channel_stops_the_start_without_revealing_it(self) -> None:
        with pytest.raises(ValueError, match="channel 2:carrierpigeon") as refused:
            notifier_from(f"{NTFY} carrierpigeon://s3cr3t@loft")

        assert "s3cr3t" not in str(refused.value)


@pytest.mark.unit
class TestLogNotifier:
    async def test_the_message_is_written_to_the_log(self) -> None:
        with capture_logs() as logs:
            await LogNotifier().send(RAISED)

        [entry] = logs
        assert entry["event"] == "fleet.message"
        assert (entry["title"], entry["body"], entry["urgent"]) == (
            RAISED.title,
            RAISED.body,
            True,
        )


@pytest.mark.unit
class TestAppriseNotifier:
    async def test_every_channel_gets_the_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        push, mail = _Channel(takes=True), _Channel(takes=True)

        await _notifier(monkeypatch, push, mail).send(RAISED)

        for channel in (push, mail):
            [call] = channel.calls
            assert (call["title"], call["body"]) == (RAISED.title, RAISED.body)

    async def test_a_raised_alert_is_a_failure_and_its_end_a_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        channel = _Channel(takes=True)
        notifier = _notifier(monkeypatch, channel)

        await notifier.send(RAISED)
        await notifier.send(OVER)

        assert [call["notify_type"] for call in channel.calls] == [
            apprise.NotifyType.FAILURE,
            apprise.NotifyType.SUCCESS,
        ]

    async def test_one_channel_that_takes_the_message_is_enough(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Trying again would repeat the message on the channel that worked."""
        push, mail = _Channel(takes=False), _Channel(takes=True)

        with capture_logs() as logs:
            await _notifier(monkeypatch, push, mail).send(RAISED)

        assert [(entry["event"], entry["channel"]) for entry in logs] == [
            ("fleet.channel_failed", "1:test")
        ]

    async def test_when_no_channel_takes_it_the_message_is_not_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notifier = _notifier(monkeypatch, _Channel(takes=False), _Channel(takes=False))

        with pytest.raises(NotifyError, match="none of 2 channels"):
            await notifier.send(RAISED)

    async def test_a_channel_that_does_not_answer_fails_after_its_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a network a request may hang; the watch must not hang with it."""
        monkeypatch.setattr(notify_module, "SEND_TIMEOUT_S", 0.05)
        mail = _Channel(takes=True)

        with capture_logs() as logs:
            await asyncio.wait_for(
                _notifier(monkeypatch, _SilentChannel(True), mail).send(RAISED), 5
            )

        assert len(mail.calls) == 1
        assert [(entry["channel"], entry["reason"]) for entry in logs] == [("1:test", "timeout")]

    async def test_the_channels_are_asked_at_the_same_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One after the other, a channel that hangs would hold up the next (review finding 4)."""
        monkeypatch.setattr(notify_module, "SEND_TIMEOUT_S", 2.0)
        mail = _Channel(takes=True)
        push = _AnsweringOnceTheOtherWasAsked(mail)

        with capture_logs() as logs:
            await asyncio.wait_for(_notifier(monkeypatch, push, mail).send(RAISED), 5)

        assert (len(push.calls), len(mail.calls)) == (1, 1)
        assert logs == []

    async def test_a_channel_that_did_not_answer_rests_and_is_asked_again_later(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A channel that hangs costs its time once, not once per message."""
        monkeypatch.setattr(notify_module, "SEND_TIMEOUT_S", 0.05)
        clock = _Monotonic()
        silent, mail = _SilentChannel(True), _Channel(takes=True)
        notifier = _notifier(monkeypatch, silent, mail, monotonic=clock)

        await asyncio.wait_for(notifier.send(RAISED), 5)
        clock.now += notify_module.REST_S - 1
        with capture_logs() as logs:
            await asyncio.wait_for(notifier.send(OVER), 5)
        resting = (len(silent.calls), len(mail.calls), logs)
        clock.now += 1
        await asyncio.wait_for(notifier.send(RAISED), 5)

        assert resting == (1, 2, [])
        assert (len(silent.calls), len(mail.calls)) == (2, 3)

    async def test_when_every_channel_rests_the_message_waits_without_asking(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(notify_module, "SEND_TIMEOUT_S", 0.05)
        silent = _SilentChannel(True)
        notifier = _notifier(monkeypatch, silent)
        with pytest.raises(NotifyError):
            await asyncio.wait_for(notifier.send(RAISED), 5)

        with pytest.raises(ChannelsRestingError, match="all 1 channels rest"):
            await asyncio.wait_for(notifier.send(RAISED), 0.04)

        assert len(silent.calls) == 1

    async def test_a_channel_that_raises_is_a_channel_that_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with capture_logs() as logs, pytest.raises(NotifyError):
            await _notifier(monkeypatch, _BrokenChannel(True)).send(RAISED)

        assert [entry["reason"] for entry in logs] == ["OSError"]
