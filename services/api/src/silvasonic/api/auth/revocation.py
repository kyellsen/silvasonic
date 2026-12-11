"""In-process revocation bus for terminating live streams on logout/revocation (ADR-0034)."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from silvasonic.api.auth.policy import Principal

#: Default per-subscriber queue capacity so slow streams never grow unbounded memory.
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 64


@dataclass(frozen=True)
class RevocationEvent:
    """In-process signal that a user, session, or API token has been revoked.

    When ``overflow=True`` on an unfiltered subscriber queue, at least one
    earlier event could not be retained without exceeding the bounded queue;
    :meth:`matches` fails closed (returns ``True`` for every principal) so a
    paused stream never silently misses its own revocation.
    """

    user_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    token_id: uuid.UUID | None = None
    overflow: bool = False

    def matches(self, principal: Principal) -> bool:
        """Return ``True`` iff this revocation event applies to *principal*."""
        if self.overflow:
            return True
        if self.user_id is not None and principal.user_id == self.user_id:
            return True
        if self.session_id is not None and principal.session_id == self.session_id:
            return True
        return self.token_id is not None and principal.token_id == self.token_id


@dataclass(eq=False, slots=True)
class _Subscriber:
    """Internal per-subscription queue and optional principal filter."""

    queue: asyncio.Queue[RevocationEvent]
    principal: Principal | None = None
    overflow_queued: bool = False


class RevocationBus:
    """In-process publish/subscribe bus notifying open streams of credential revocation."""

    def __init__(self, *, max_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE) -> None:
        """Create a bus whose per-subscriber queues hold at most *max_queue_size* events."""
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        self._max_queue_size = max_queue_size
        self._subscribers: set[_Subscriber] = set()

    @property
    def subscriber_count(self) -> int:
        """Number of currently active stream subscribers."""
        return len(self._subscribers)

    @asynccontextmanager
    async def subscribe(
        self,
        principal: Principal | None = None,
    ) -> AsyncGenerator[asyncio.Queue[RevocationEvent]]:
        """Subscribe to revocation events until the context exits.

        When *principal* is given, only events matching *principal* are queued
        so unrelated revocations cannot fill or overflow this stream's queue.
        Unfiltered subscribers (``principal=None``) receive all events and fail
        closed with ``RevocationEvent(overflow=True)`` if their bounded queue
        overflows while paused.
        """
        queue: asyncio.Queue[RevocationEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        subscriber = _Subscriber(queue=queue, principal=principal)
        self._subscribers.add(subscriber)
        try:
            yield queue
        finally:
            self._subscribers.discard(subscriber)

    def publish(
        self,
        *,
        user_id: uuid.UUID | None = None,
        session_id: uuid.UUID | None = None,
        token_id: uuid.UUID | None = None,
    ) -> int:
        """Publish one revocation event to matching subscribers without blocking.

        Returns the number of subscribers notified.  Per-principal subscribers
        ignore unrelated events and keep already-queued matching events intact
        when full.  Unfiltered subscribers replace an overflowing backlog with a
        sticky ``RevocationEvent(overflow=True)`` sentinel (fail-closed) until
        the consumer drains it, so revocation delivery never blocks, leaks
        memory, or silently drops a paused stream's revocation.
        """
        if user_id is None and session_id is None and token_id is None:
            raise ValueError("publish() requires at least one of user_id, session_id, or token_id")
        event = RevocationEvent(user_id=user_id, session_id=session_id, token_id=token_id)
        notified = 0
        for sub in tuple(self._subscribers):
            if sub.principal is not None and not event.matches(sub.principal):
                continue
            notified += 1
            if sub.queue.empty():
                sub.overflow_queued = False
            if sub.overflow_queued:
                continue
            if sub.queue.full():
                if sub.principal is not None:
                    continue
                while True:
                    try:
                        sub.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                with contextlib.suppress(asyncio.QueueFull):
                    sub.queue.put_nowait(RevocationEvent(overflow=True))
                    sub.overflow_queued = True
                continue
            with contextlib.suppress(asyncio.QueueFull):
                sub.queue.put_nowait(event)
        return notified
