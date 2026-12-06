"""The live log line the Controller's log forwarder publishes (ADR-0022).

The forwarder (``silvasonic.controller.log_forwarder``) follows the output of
every Tier 2 container the Controller manages and publishes each line as one
JSON object on the Redis Pub/Sub channel :data:`LOGS_CHANNEL`.  Pub/Sub keeps
nothing: a line reaches the subscribers connected at that moment, or no one.

:class:`LogPayload` is the shape a reader may rely on.  It is lenient on
purpose: a log line may hold anything, so only the routing fields are typed,
and the rest is checked by the reader that turns it into something it shows
(the Station API's ``LogLine``).  A payload that does not validate is a line
to drop, never an error of the reader.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

#: The Redis Pub/Sub channel of the live log lines.
LOGS_CHANNEL = "silvasonic:logs"

#: ``level`` of a line that was not structlog JSON (a traceback, a banner, or
#: every line of a service that logs with the console renderer).
RAW_LEVEL = "raw"

#: Keys of :attr:`LogPayload.fields` that are the forwarder's notes about the
#: line, never keys a service logged: ``truncated_fields`` and
#: ``dropped_fields`` name the values it cut or dropped, ``truncated_line``
#: holds the bytes of a line too long to put together whole.  A logged key of
#: one of these names reaches ``fields`` as ``logged_<name>``.
FORWARDER_NOTES = ("truncated_fields", "dropped_fields", "truncated_line")
LOGGED_NOTE_PREFIX = "logged_"


class LogPayload(BaseModel):
    """One forwarded log line (ADR-0022 log payload).

    Attributes:
        service: The ``io.silvasonic.service`` label of the container
            (``recorder``, ``birdnet``, ``bats``).
        instance_id: Its ``io.silvasonic.device_id`` label: a microphone's
            hardware id for a Recorder, the worker's name for a singleton.
        container_name: The container's name.
        level: structlog's level name, or :data:`RAW_LEVEL`; any JSON value,
            since a library may print a level of its own scheme (pino's ``30``).
        message: structlog's ``event`` (any JSON value), or the raw line.
        timestamp: structlog's timestamp, or when the forwarder read a raw line.
        logger: structlog's logger name, if the line had one.
        exc_info: The exception structlog rendered, if any.
        stack_info: The stack structlog rendered, if any.
        fields: Every other key of a structlog line (``exception`` among
            them), as the service logged it.  The forwarder cuts a value
            whose JSON is above 8 KiB to text and names it in
            ``truncated_fields``, and drops the largest entries of a
            payload above 32 KiB, naming them in ``dropped_fields``.  A line
            longer than the forwarder puts together goes out raw and cut, with
            its length in ``truncated_line`` (:data:`FORWARDER_NOTES`).
    """

    model_config = ConfigDict(extra="ignore")

    service: str
    instance_id: str
    container_name: str = ""
    level: Any = "info"
    message: Any = ""
    timestamp: Any = None
    logger: Any = None
    exc_info: Any = None
    stack_info: Any = None
    fields: dict[str, Any] = {}

    @field_validator("fields", mode="before")
    @classmethod
    def _fields_or_none(cls, value: Any) -> Any:
        """A ``fields`` that is no object costs itself, never the line."""
        return value if isinstance(value, dict) else {}
