"""Choosing a language for ``common_name`` and ``description`` (AGENTS.md §2).

The database keeps every name as a dictionary by language tag.  A species
carries the whole dictionary (``common_names``) and, for convenience, the
entry for the language the client asked for (``common_name``); a detection
carries only the chosen name, since a dictionary of dozens of languages in
every row of a page would cost more than it helps.  The client still owns
all wording of its own.

**The chain** is the same wherever a text is chosen: the languages of
``Accept-Language``, best first; then English; then nothing — a name falls
back to the scientific name, a description to ``null``.  A response chosen
this way carries ``Vary: Accept-Language``, so no cache hands one language's
names to another.
"""

import re
from collections.abc import Mapping, Sequence

#: The station's language until it has a setting of its own (see README).
STATION_LANGUAGE = "en"

#: The language tried after the client's, before giving up on a text.
FALLBACK_LANGUAGE = "en"

# Only tags of this form are used; anything else in the header is ignored.
_TAG = re.compile(r"^[a-z]{1,8}(?:-[a-z0-9]{1,8})*$")


def parse_accept_language(header: str | None) -> list[str]:
    """Return the language tags of an ``Accept-Language`` header, best first.

    Tags are lower-cased; a regional tag is followed by its primary language
    (``de-at`` then ``de``).  ``*``, ``q=0`` and malformed entries are left out.

    >>> parse_accept_language("en;q=0.5, de-AT, fr;q=0")
    ['de-at', 'de', 'en']
    """
    if not header:
        return []
    weighted: list[tuple[float, int, str]] = []
    for position, entry in enumerate(header.split(",")):
        tag, _, params = entry.strip().partition(";")
        tag = tag.strip().lower()
        if not _TAG.match(tag):
            continue
        quality = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if quality > 0:
            weighted.append((-quality, position, tag))
    tags: list[str] = []
    for _, _, tag in sorted(weighted):
        for candidate in (tag, tag.split("-", 1)[0]):
            if candidate not in tags:
                tags.append(candidate)
    return tags


def language_candidates(preferred: Sequence[str]) -> list[str]:
    """The languages to try in order: the client's, then English."""
    candidates = list(preferred)
    if FALLBACK_LANGUAGE not in candidates:
        candidates.append(FALLBACK_LANGUAGE)
    return candidates


def pick(texts: Mapping[str, object], preferred: Sequence[str]) -> tuple[str, str] | None:
    """Return ``(language, text)`` of the best entry of ``texts``, or ``None``.

    The client's languages come first, then English; when neither has an
    entry, ``None`` — the caller shows the scientific name, or no description.
    """
    available = {
        key.lower(): (key, value)
        for key, value in texts.items()
        if isinstance(value, str) and value.strip()
    }
    for tag in language_candidates(preferred):
        if tag in available:
            key, value = available[tag]
            return key, str(value)
    return None


def localized_texts(texts: Mapping[str, object]) -> dict[str, str]:
    """The entries of a stored dictionary that are text, for ``common_names``."""
    return {key: value for key, value in texts.items() if isinstance(value, str)}
