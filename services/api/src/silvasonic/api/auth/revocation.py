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
    """In-process signal that a user, session, or API token has been revoked."""

    user_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    token_id: uuid.UUID | None = None

    def matches(self, principal: Principal) -> bool:
        """Return ``True`` iff this revocation event applies to *principal*."""
        if self.user_id is not None and principal.user_id == self.user_id:
            return True
        if self.session_id is not None and principal.session_id == self.session_id:
            return True
        return self.token_id is not None and principal.token_id == self.token_id


class RevocationBus:
    """In-process publish/subscribe bus notifying open streams of credential revocation."""

    def __init__(self, *, max_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE) -> None:
        """Create a bus whose per-subscriber queues hold at most *max_queue_size* events."""
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[RevocationEvent]] = set()

    @property
    def subscriber_count(self) -> int:
        """Number of currently active stream subscribers."""
        return len(self._subscribers)

    @asynccontextmanager
    async def subscribe(self) -> AsyncGenerator[asyncio.Queue[RevocationEvent]]:
        """Subscribe to revocation events until the context exits."""
        queue: asyncio.Queue[RevocationEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def publish(
        self,
        *,
        user_id: uuid.UUID | None = None,
        session_id: uuid.UUID | None = None,
        token_id: uuid.UUID | None = None,
    ) -> int:
        """Publish one revocation event to all active subscribers without blocking.

        Returns the number of subscribers notified.  If a subscriber's bounded
        queue is full, its oldest pending event is dropped first so revocation
        delivery never stalls callers or leaks memory.
        """
        if user_id is None and session_id is None and token_id is None:
            raise ValueError("publish() requires at least one of user_id, session_id, or token_id")
        event = RevocationEvent(user_id=user_id, session_id=session_id, token_id=token_id)
        for queue in tuple(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)
        return len(self._subscribers)
