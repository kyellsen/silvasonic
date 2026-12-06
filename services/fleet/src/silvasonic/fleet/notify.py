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

The channels are asked at the same time, and each has
:data:`SEND_TIMEOUT_S` seconds to take a message: without a network a
request may wait for a long time.  A channel that did not answer in time
rests for :data:`REST_S` seconds and the messages meanwhile go through the
others, so a channel that hangs costs its time once, not once per message.
When every channel rests or fails, the message stays due.  Apprise runs a
plugin that blocks in a thread of its own pool; a request it stopped
waiting for may finish there later.  The watch sends apart from judging
(:mod:`silvasonic.fleet.watch`), so even a slow round of messages never
keeps a station from being judged.

A URL carries its channel's secret.  It is never logged: a channel is named
by its position and its scheme.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import Protocol

import apprise
import structlog
from silvasonic.fleet.messages import Message

logger = structlog.get_logger()

#: Seconds one channel may take for one message before it counts as failed.
SEND_TIMEOUT_S = 30.0

#: Seconds a channel that did not answer in time is left out before it is asked again.
REST_S = 300.0


class NotifyError(Exception):
    """No channel took the message."""


class ChannelsRestingError(NotifyError):
    """Every channel rests: no message can leave now, not only this one."""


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

    def __init__(
        self, urls: Sequence[str], *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        """Set the channels up.

        Args:
            urls: One Apprise URL per channel.
            monotonic: The clock a channel's rest is measured on.

        Raises:
            ValueError: If Apprise does not understand a URL.  The server then
                does not start: an alarm that cannot leave is worse than none.
        """
        self._monotonic = monotonic
        self._channels: list[tuple[str, apprise.Apprise]] = []
        #: Monotonic time until which a channel that did not answer rests, by name.
        self._resting_until: dict[str, float] = {}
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
        """Send through every channel at once; one that takes the message is enough."""
        kind = apprise.NotifyType.FAILURE if message.urgent else apprise.NotifyType.SUCCESS
        now = self._monotonic()
        awake = [
            (name, channel)
            for name, channel in self._channels
            if self._resting_until.get(name, 0.0) <= now
        ]
        if not awake:
            raise ChannelsRestingError(f"all {len(self._channels)} channels rest")
        outcomes = await asyncio.gather(
            *(self._ask(name, channel, message, kind) for name, channel in awake)
        )
        if not any(outcomes):
            resting = len(self._channels) - len(awake)
            raise NotifyError(
                f"none of {len(self._channels)} channels took the message ({resting} resting)"
            )

    async def _ask(
        self, name: str, channel: apprise.Apprise, message: Message, kind: apprise.NotifyType
    ) -> bool:
        """Whether ``channel`` took ``message``; a failure is logged, never raised."""
        try:
            took = await asyncio.wait_for(
                channel.async_notify(title=message.title, body=message.body, notify_type=kind),
                SEND_TIMEOUT_S,
            )
        except TimeoutError:
            self._resting_until[name] = self._monotonic() + REST_S
            took, reason = False, "timeout"
        except Exception as exc:
            # A plugin that raises is a channel that failed, not a watch that stops.
            took, reason = False, type(exc).__name__
        else:
            reason = "refused"
        if not took:
            logger.warning("fleet.channel_failed", channel=name, reason=reason, title=message.title)
        return bool(took)


def notifier_from(notify_urls: str) -> Notifier:
    """The notifier for a value of ``NOTIFY_URLS``; the log when it is empty."""
    urls = split_urls(notify_urls)
    return AppriseNotifier(urls) if urls else LogNotifier()
