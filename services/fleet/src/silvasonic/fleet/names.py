"""The names of a station and a microphone, as the server keeps and shows them.

A name is the station's own words and reaches a person in a push title.
The server keeps it on one line, without control or format characters
(``Cc``, ``Cf``: escape sequences, zero-width and bidi characters that make
a text read other than it is), and at most :data:`NAME_CHARS` characters:
a channel refuses a message that is too long, an alert keeps its name for
good, and a name must not pass for a sentence of the server's (review P4,
review of 2026-12-06 S3 and L4).
"""

import unicodedata

#: Characters of a station's or a microphone's name the server keeps and shows.
NAME_CHARS = 80

_HIDDEN = frozenset({"Cc", "Cf"})


def short_name(name: str) -> str:
    """A name on one line, without hidden characters, cut to :data:`NAME_CHARS`."""
    shown = "".join(
        char for char in name if unicodedata.category(char) not in _HIDDEN or char.isspace()
    )
    flat = " ".join(shown.split())
    return flat if len(flat) <= NAME_CHARS else flat[: NAME_CHARS - 1] + "…"
