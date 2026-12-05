"""The channels a message leaves through (ADR-0047 §2.6).

Channels are configured, not coded: ``SILVASONIC_FLEET_SERVER_NOTIFY_URLS``
holds one Apprise URL per channel, separated by spaces or line breaks, for
example ``ntfys://<token>@ntfy.example.org/silvasonic`` and
``mailtos://<user>:<password>@example.org?to=someone@example.org``.  Which
channels there are is `Apprise's list <https://github.com/caronc/apprise/wiki>`_.
With no URL a message is written to the log and counts as sent.

A message counts as sent when one channel took it.  The second channel is
there for the day the first is down, so a channel that fails is logged and
not tried again for that message: trying again would repeat the message on
the channel that worked.  When every channel fails the message stays due
and the next pass tries again.

A URL carries its channel's secret.  It is never logged: a channel is named
by its position and its scheme.
"""

from collections.abc import Sequence
from typing import Protocol

import apprise
import structlog
from silvasonic.fleet.messages import Message

logger = structlog.get_logger()


class NotifyError(Exception):
    """No channel took the message."""


class Notifier(Protocol):
    """Something that sends a message, or raises :class:`NotifyError`."""

    async def send(self, message: Message) -> None:
        """Send ``message`` through the configured channels."""
        ...


class LogNotifier:
    """No channel is configured: the message goes to the log."""

    async def send(self, message: Message) -> None:
        """Write the message to the log."""
        logger.warning(
            "fleet.message", title=message.title, body=message.body, urgent=message.urgent
        )


def scheme_of(url: str) -> str:
    """The scheme of a channel URL, the one part of it that may be logged."""
    scheme, separator, _ = url.partition("://")
    return scheme.lower() if separator else "?"


def split_urls(value: str) -> list[str]:
    """The URLs of ``NOTIFY_URLS``: separated by spaces or line breaks."""
    return value.split()


class AppriseNotifier:
    """Sends through Apprise, one channel per URL."""

    def __init__(self, urls: Sequence[str]) -> None:
        """Set the channels up.

        Raises:
            ValueError: If Apprise does not understand a URL.  The server then
                does not start: an alarm that cannot leave is worse than none.
        """
        self._channels: list[tuple[str, apprise.Apprise]] = []
        for position, url in enumerate(urls, start=1):
            channel = apprise.Apprise()
            name = f"{position}:{scheme_of(url)}"
            if not channel.add(url):
                raise ValueError(
                    f"SILVASONIC_FLEET_SERVER_NOTIFY_URLS: channel {name} is no URL Apprise knows"
                )
            self._channels.append((name, channel))

    @property
    def channels(self) -> list[str]:
        """The channels by position and scheme, as the log names them."""
        return [name for name, _ in self._channels]

    async def send(self, message: Message) -> None:
        """Send through every channel; one that takes the message is enough."""
        kind = apprise.NotifyType.FAILURE if message.urgent else apprise.NotifyType.SUCCESS
        taken = 0
        for name, channel in self._channels:
            if await channel.async_notify(title=message.title, body=message.body, notify_type=kind):
                taken += 1
            else:
                logger.warning("fleet.channel_failed", channel=name, title=message.title)
        if not taken:
            raise NotifyError(f"none of {len(self._channels)} channels took the message")


def notifier_from(notify_urls: str) -> Notifier:
    """The notifier for a value of ``NOTIFY_URLS``; the log when it is empty."""
    urls = split_urls(notify_urls)
    return AppriseNotifier(urls) if urls else LogNotifier()
