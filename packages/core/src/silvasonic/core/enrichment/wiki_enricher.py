"""Wikipedia species enrichment.

Fetches a description and a picture of a species from Wikipedia and stores
them on its ``species`` row and in the workspace, so that the station can
show them without internet access later.  English and German texts are both
fetched, so the interface can switch language instantly.

Three rules shape this module:

*   **No network call inside a database transaction.**  The station database
    is SQLite: every transaction holds the write lock (ADR-0037).  A lookup
    reads the row in one short transaction, talks to Wikipedia with none
    open, and writes the result in a second short one.
*   **Only what can be attributed is kept.**  Wikipedia text is licensed
    CC BY-SA 4.0: its source article and licence are stored per language.
    A picture is taken only from Wikimedia Commons, whose files are all under
    free licences; author, licence and file page are read from the Commons
    API and stored with it.  A picture without that information is not kept.
    Pictures from a language Wikipedia's own uploads (often non-free, used
    there under fair use) are never taken.
*   **Text, never HTML.**  Descriptions are stored as plain text, so nothing
    from outside can carry markup or script into the interface.

Storage follows the Two-Worlds architecture (ADR-0005): pictures are runtime
data under ``wiki/img/`` in the workspace of the analyzer that owns the
species (ADR-0008), named after the species id.  The Station API reads them
there, by the row's ``analyzer``.

Enrichment is best effort.  It needs the ``species`` row that an analyzer
registers with the first detection of a label (``silvasonic.birdnet.species``,
``silvasonic.bats.species``), looks up only the rows of that analyzer, skips
sound classes that are not species, and asks Wikipedia about one species at
most once per ``RETRY_INTERVAL_S`` until the row is complete.  The article is
found by the row's scientific name, so the format of an analyzer's labels does
not matter here: the analyzer says which species a label stands for
(``species_id_of``).

Nothing here is called from the analysis loop: the lookups run in a task of
their own (``enrichment_task``).  When Wikipedia cannot be reached at all,
``WikiUnreachableError`` tells that task to back off; it is not counted as a
lookup, so the species is asked about again as soon as the station is online.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import structlog
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.core.schemas.species import NON_SPECIES_CATEGORIES, is_species
from sqlalchemy import select, update

log = structlog.get_logger()

# Wikipedia REST API: summary of an article
_WIKI_API = "https://{lang}.wikipedia.org/api/rest_v1/page/summary/{title}"
# Wikimedia Commons API: author and licence of a file
_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
# Hosts that serve Commons files: originals on ``upload``, thumbnails on
# both.  The path says whose file it is: ``/wikipedia/commons/`` is Commons,
# ``/wikipedia/<lang>/`` a language Wikipedia's own upload.
_WIKIMEDIA_FILE_HOSTS = frozenset({"upload.wikimedia.org", "thumb.wikimedia.org"})
_COMMONS_PATH = "/wikipedia/commons/"

# Licence of all Wikipedia article text
TEXT_LICENSE = "CC BY-SA 4.0"
TEXT_LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"

# User-Agent per Wikimedia policy
_USER_AGENT = "Silvasonic/1.0 (https://github.com/kyellsen/silvasonic; bioacoustic monitoring)"

# Cached species images, relative to the analyzer's workspace root.
# ``species.image_path`` holds this directory plus the file name.
_WIKI_IMG_DIR = Path("wiki/img")

# Thumbnail width to download (good balance: card + hero banner).  Wikimedia
# renders thumbnails only in its standard widths (… 330, 500, 960, 1280 …);
# any other width is answered with HTTP 400.
_THUMB_WIDTH = 960

# File types whose Wikimedia thumbnail keeps the original's name, mapped to
# the suffix the picture is stored under; the Station API serves exactly
# these.  An SVG's thumbnail is a PNG named ``<width>px-<name>.svg.png``.
_THUMB_SUFFIXES = {
    ".jpg": ".jpg",
    ".jpeg": ".jpg",
    ".png": ".png",
    ".gif": ".gif",
    ".webp": ".webp",
}

# Raster formats a Wikimedia thumbnail comes in.  SVG is left out on purpose:
# it can carry script, and the thumbnail of an SVG original is a PNG.
_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})

# Upper size of one cached picture.  A 960 px thumbnail is a few hundred kB
# as JPEG and seldom above 2 MB as PNG; 8 MiB leaves room for a tall PNG and
# still bounds what a wrong or hostile answer can take from memory and disk.
_MAX_IMAGE_BYTES = 8 * 1024 * 1024

# A download in progress is ``<picture>.part`` beside the picture.  No
# ``species.image_path`` names such a file, so what a crash leaves of one is
# never taken for the picture; the next download of it starts it afresh.
_PART_SUFFIX = ".part"

# Rate limiting: minimum seconds between Wikipedia API calls
_MIN_REQUEST_INTERVAL_S = 0.5

# A species whose lookup failed or stayed incomplete (no article, no picture,
# station offline) is not looked up again before this much time has passed.
RETRY_INTERVAL_S = 6 * 3600.0

# species id -> monotonic time of the earliest next lookup (per process)
_next_attempt: dict[str, float] = {}

#: How an analyzer names the ``species.id`` a label of its model stands for.
SpeciesIdOf = Callable[[str], str]

_TAG = re.compile(r"<[^>]+>")
# A "<" that would open a tag, comment or declaration: before a letter, "/", "!" or "?"
_TAG_OPEN = re.compile(r"<(?=[A-Za-z/!?])")
_SPACE = re.compile(r"\s+")
# Hash directories of a Commons file: ``a/a9/Name.jpg``
_HASH_DIR_1 = re.compile(r"[0-9a-f]")
_HASH_DIR_2 = re.compile(r"[0-9a-f]{2}")


class WikiUnreachableError(Exception):
    """Wikimedia gave no usable answer for now.

    The station is offline, or a Wikimedia server is down or rate-limits us.
    The caller backs off and asks again; it never counts as a finished lookup.
    """


def _unavailable(status_code: int) -> bool:
    """Whether an HTTP status says "not now" rather than "not there"."""
    return status_code in (408, 429) or 500 <= status_code <= 599


@dataclass
class ImageAttribution:
    """What a picture's licence asks to be shown with it."""

    author: str
    license: str
    license_url: str | None
    page_url: str


@dataclass
class WikiEnrichmentResult:
    """Typed result from a Wikipedia enrichment operation."""

    descriptions: dict[str, str] = field(default_factory=dict)
    description_sources: dict[str, dict[str, str]] = field(default_factory=dict)
    # Relative to the analyzer's workspace; None if there is no picture on disk
    image_path: str | None = None
    image_source: str | None = None
    image_author: str | None = None
    image_license: str | None = None
    image_license_url: str | None = None
    wiki_urls: dict[str, str | None] = field(default_factory=lambda: {"en": None, "de": None})
    # True when nothing is left to look up: the row has a description and a
    # picture, or is a sound class that no article describes
    settled: bool = False


def plain_text(markup: str) -> str:
    """Reduce HTML to plain text: entities decoded, tags removed, spaces collapsed.

    Entities are decoded *before* tags are removed, so ``&lt;script&gt;`` is
    removed as the tag it stands for instead of being stored as one.  Both
    steps repeat until the text no longer changes: markup encoded twice, or a
    tag split by another, would survive a single pass.  Each pass that changes
    anything shortens the text, so the loop ends.

    A tag that is never closed (``<img src=x onerror=…`` at the end of the
    text) is not matched by the tag pattern; its ``<`` is dropped afterwards,
    so no ``<`` that could open a tag reaches the database.  A ``<`` before a
    digit or a space (``< 5 cm``) stays.
    """
    text = markup
    while (reduced := _TAG.sub(" ", html.unescape(text))) != text:
        text = reduced
    return _SPACE.sub(" ", _TAG_OPEN.sub("", text)).strip()


def _http_url(value: object) -> str | None:
    """``value`` if it is an absolute http(s) URL, otherwise ``None``.

    Whatever Wikimedia names as a link is stored and shown as one later, so a
    ``javascript:`` or ``data:`` URL, a relative one, or one with white space
    or control characters in it counts as missing.
    """
    if not isinstance(value, str):
        return None
    url = value.strip()
    if any(char.isspace() or not char.isprintable() for char in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return url


def _commons_path(url: object) -> str | None:
    """Path of a Commons file below ``/wikipedia/commons/``, or ``None``.

    Only scheme, host and path count.  Wikipedia's REST API appends a
    tracking query to the picture URLs it names
    (``?utm_source=…&utm_campaign=api&utm_content=thumbnail``); query and
    fragment are dropped, so they never end up in a file name.  The path stays
    percent-encoded, as Wikimedia serves it.
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.hostname not in _WIKIMEDIA_FILE_HOSTS:
        return None
    if not parts.path.startswith(_COMMONS_PATH):
        return None
    return parts.path[len(_COMMONS_PATH) :] or None


def _commons_url(url: object) -> str | None:
    """``url`` without query and fragment if it names a Commons file, otherwise ``None``."""
    path = _commons_path(url)
    if path is None:
        return None
    host = urlsplit(str(url).strip()).hostname
    return f"https://{host}{_COMMONS_PATH}{path}"


def _commons_segments(url: object) -> tuple[str, str, str, str | None] | None:
    """Hash directories, file name and thumbnail name of a Commons URL.

    ``a/a9/Name.jpg`` gives ``("a", "a9", "Name.jpg", None)``;
    ``thumb/a/a9/Name.jpg/330px-Name.jpg`` gives the thumbnail name last.
    """
    path = _commons_path(url)
    if path is None:
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if parts[0] == "thumb" and len(parts) == 5:
        first, second, name, thumb = parts[1:]
    elif len(parts) == 3:
        (first, second, name), thumb = parts, None
    else:
        return None
    if not (_HASH_DIR_1.fullmatch(first) and _HASH_DIR_2.fullmatch(second)):
        return None
    return first, second, name, thumb


def _is_commons(url: object) -> bool:
    """Whether ``url`` names a file on Commons, as an original or a thumbnail."""
    return _commons_segments(url) is not None


def _make_thumb_url(original_url: str, width: int = _THUMB_WIDTH) -> str | None:
    """Wikimedia thumbnail URL of a Commons original or thumbnail, ``width`` px wide.

    Wikimedia thumb URL pattern:
        .../commons/thumb/{hash}/{filename}/{width}px-{filename}

    Example:
        Input:  https://upload.wikimedia.org/wikipedia/commons/a/a9/Common_Blackbird.jpg
        Output: https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Common_Blackbird.jpg/960px-Common_Blackbird.jpg

    ``None`` for a URL that names no Commons file, and for a file type whose
    thumbnail is named otherwise (TIFF, PDF, video): the thumbnail the
    article names is used for those.
    """
    segments = _commons_segments(original_url)
    if segments is None:
        return None
    first, second, name, _thumb = segments
    suffix = Path(unquote(name)).suffix.lower()
    if suffix == ".svg":
        thumb_name = f"{width}px-{name}.png"
    elif suffix in _THUMB_SUFFIXES:
        thumb_name = f"{width}px-{name}"
    else:
        return None
    host = urlsplit(original_url.strip()).hostname
    return f"https://{host}{_COMMONS_PATH}thumb/{first}/{second}/{name}/{thumb_name}"


def _commons_file_name(url: str) -> str | None:
    """``File:…`` title of a Commons upload or thumbnail URL, ``None`` if it names none."""
    segments = _commons_segments(url)
    if segments is None:
        return None
    return "File:" + unquote(segments[2])


def _stored_suffix(download_url: str) -> str | None:
    """Suffix a downloaded thumbnail is stored under, ``None`` if the API would not serve it."""
    name = unquote(urlsplit(download_url).path.rsplit("/", 1)[-1])
    return _THUMB_SUFFIXES.get(Path(name).suffix.lower())


async def fetch_wiki_summary(scientific_name: str, lang: str) -> dict[str, Any] | None:
    """Fetch a Wikipedia page summary for a species.

    Args:
        scientific_name: Scientific species name (e.g. 'Turdus merula')
        lang: Wikipedia language code ('en' or 'de')

    Returns:
        Dict with keys: extract (plain text), thumbnail_url, original_image_url,
        original_image_width, wiki_page_url, short_description. Or None on
        failure.

    Raises:
        WikiUnreachableError: No answer at all (no route, DNS failure,
            timeout), a server error, or a rate limit that outlasts the short
            retries here.  The caller decides when to try again.
    """
    title = scientific_name.replace(" ", "_")
    url = _WIKI_API.format(lang=lang, title=title)

    retries = 3
    for attempt in range(retries):
        try:
            async with httpx.AsyncClient(
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=True,
                timeout=15.0,
            ) as client:
                resp = await client.get(url)
                if resp.status_code == 429:
                    if attempt == retries - 1:
                        msg = f"HTTP 429 from {lang}.wikipedia.org"
                        raise WikiUnreachableError(msg)
                    # Rate limited — back off
                    wait = 2.0 * (attempt + 1)
                    log.warning(
                        "wiki_rate_limited",
                        species=scientific_name,
                        lang=lang,
                        retry_in=wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                if _unavailable(resp.status_code):
                    msg = f"HTTP {resp.status_code} from {lang}.wikipedia.org"
                    raise WikiUnreachableError(msg)
                if resp.status_code != 200:
                    log.warning(
                        "wiki_fetch_failed",
                        species=scientific_name,
                        lang=lang,
                        status=resp.status_code,
                    )
                    return None

                data = resp.json()

                return {
                    "extract": plain_text(data.get("extract", "")),
                    "thumbnail_url": (data.get("thumbnail") or {}).get("source"),
                    "original_image_url": (data.get("originalimage") or {}).get("source"),
                    "original_image_width": (data.get("originalimage") or {}).get("width"),
                    "wiki_page_url": _http_url(
                        (data.get("content_urls", {}).get("desktop") or {}).get("page")
                    ),
                    "short_description": plain_text(data.get("description", "")),
                }

        except WikiUnreachableError:
            raise

        except httpx.TransportError as exc:
            raise WikiUnreachableError(f"{type(exc).__name__}: {exc}") from exc

        except Exception:
            log.exception(
                "wiki_fetch_error",
                species=scientific_name,
                lang=lang,
                attempt=attempt + 1,
            )
            if attempt < retries - 1:
                await asyncio.sleep(1.0)

    return None


async def fetch_commons_attribution(image_url: str) -> ImageAttribution | None:
    """Read author, licence and file page of a Commons file.

    Returns ``None`` for a file not on Commons, on failure, or when Commons
    names no licence: such a picture cannot be shown with its attribution.

    Raises:
        WikiUnreachableError: Commons gave no answer, a server error or a
            rate limit.  The caller decides when to try again.
    """
    title = _commons_file_name(image_url)
    if title is None:
        return None
    params = {
        "action": "query",
        "format": "json",
        "prop": "imageinfo",
        "iiprop": "extmetadata|url",
        "titles": title,
    }
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
            timeout=15.0,
        ) as client:
            resp = await client.get(_COMMONS_API, params=params)
        if _unavailable(resp.status_code):
            msg = f"HTTP {resp.status_code} from Commons"
            raise WikiUnreachableError(msg)
        if resp.status_code != 200:
            log.warning("commons_metadata_failed", url=image_url, status=resp.status_code)
            return None
        pages = resp.json().get("query", {}).get("pages", {})
        info = next(iter(pages.values()), {}).get("imageinfo", [{}])[0]
    except WikiUnreachableError:
        raise
    except httpx.TransportError as exc:
        msg = f"Commons: {type(exc).__name__}: {exc}"
        raise WikiUnreachableError(msg) from exc
    except Exception:
        log.exception("commons_metadata_error", url=image_url)
        return None

    meta = info.get("extmetadata", {})

    def value(key: str) -> str:
        return plain_text(str((meta.get(key) or {}).get("value", "")))

    license_name = value("LicenseShortName")
    page_url = _http_url(info.get("descriptionurl"))
    if not license_name or not page_url:
        log.warning("commons_license_unknown", url=image_url)
        return None
    return ImageAttribution(
        author=value("Artist") or value("Credit") or "Unknown",
        license=license_name,
        license_url=_http_url(value("LicenseUrl")),
        page_url=page_url,
    )


async def _download_image(url: str, dest_path: Path) -> bool:
    """Download an image from Wikimedia and put it in place whole, or not at all.

    The body is streamed to ``<dest_path>.part`` in the same directory and
    renamed over the destination only once it is complete and on disk.  A
    file at ``dest_path`` is therefore always a whole picture, and a refetch
    that fails leaves the old one alone.  An answer that is not a raster
    image, is empty or exceeds ``_MAX_IMAGE_BYTES`` is refused.

    Args:
        url: Image URL (should be a Wikimedia thumb URL)
        dest_path: Absolute path to save the image (in workspace)

    Returns:
        True if the picture is in place.

    Raises:
        WikiUnreachableError: The server gave no answer, a server error or a
            rate limit.  The caller decides when to try again.
    """
    part_path = dest_path.with_name(dest_path.name + _PART_SUFFIX)
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        async with (
            httpx.AsyncClient(
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=True,
                timeout=30.0,
            ) as client,
            client.stream("GET", url) as resp,
        ):
            if _unavailable(resp.status_code):
                msg = f"HTTP {resp.status_code} for a picture from Wikimedia"
                raise WikiUnreachableError(msg)
            if resp.status_code != 200:
                log.warning("image_download_failed", url=url, status=resp.status_code)
                return False
            content_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in _IMAGE_TYPES:
                log.warning("image_download_not_an_image", url=url, content_type=content_type)
                return False
            announced = resp.headers.get("content-length", "")
            if announced.isdigit() and int(announced) > _MAX_IMAGE_BYTES:
                log.warning("image_download_too_large", url=url, size=int(announced))
                return False

            size = 0
            with part_path.open("wb") as part:
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_IMAGE_BYTES:
                        log.warning("image_download_too_large", url=url, size=size)
                        return False
                    part.write(chunk)
                # On disk before the rename: a power cut must not leave an
                # empty file under the picture's name
                part.flush()
                os.fsync(part.fileno())

        if size == 0:
            log.warning("image_download_empty", url=url)
            return False
        os.replace(part_path, dest_path)
        log.info("image_downloaded", url=url, dest=str(dest_path), size_kb=size // 1024)
        return True

    except WikiUnreachableError:
        raise

    except httpx.TransportError as exc:
        msg = f"picture download: {type(exc).__name__}: {exc}"
        raise WikiUnreachableError(msg) from exc

    except Exception:
        log.exception("image_download_error", url=url)
        return False

    finally:
        # Gone already after the rename; otherwise a partial file, also when
        # the task was cancelled mid-download
        with contextlib.suppress(OSError):
            part_path.unlink(missing_ok=True)


def _cached(species: Species, workspace_dir: Path, scientific_name: str) -> WikiEnrichmentResult:
    """Build a result from what the ``species`` row and the workspace already hold."""
    descriptions = species.descriptions if isinstance(species.descriptions, dict) else {}
    sources = species.description_sources if isinstance(species.description_sources, dict) else {}
    on_disk = bool(species.image_path) and (workspace_dir / str(species.image_path)).exists()
    title = scientific_name.replace(" ", "_")
    return WikiEnrichmentResult(
        descriptions=dict(descriptions),
        description_sources=dict(sources),
        image_path=species.image_path if on_disk else None,
        image_source=species.image_source,
        image_author=species.image_author,
        image_license=species.image_license,
        image_license_url=species.image_license_url,
        wiki_urls={
            "en": f"https://en.wikipedia.org/wiki/{title}",
            "de": f"https://de.wikipedia.org/wiki/{title}",
        },
    )


def _download_candidates(source_data: dict[str, Any]) -> list[str]:
    """Thumbnail URLs to try, best first, without query.

    The ``_THUMB_WIDTH`` thumbnail of the original first, unless the summary
    says the original is narrower (Wikimedia renders no thumbnail wider than
    its original); then the one the article names, if it is a rendering of
    the same file, whose attribution was read.  A URL whose picture the
    Station API would not serve is left out.
    """
    original = source_data.get("original_image_url")
    original_segments = _commons_segments(original)
    width = source_data.get("original_image_width")
    candidates: list[str | None] = []
    if not (isinstance(width, int) and width < _THUMB_WIDTH):
        candidates.append(_make_thumb_url(str(original or ""), _THUMB_WIDTH))
    thumb = source_data.get("thumbnail_url")
    thumb_segments = _commons_segments(thumb)
    if original_segments and thumb_segments and thumb_segments[:3] == original_segments[:3]:
        candidates.append(_commons_url(thumb))
    return list(dict.fromkeys(url for url in candidates if url and _stored_suffix(url)))


async def _fetch_picture(
    source_data: dict[str, Any], species_id: str, workspace_dir: Path, force: bool
) -> tuple[str, ImageAttribution] | None:
    """Download the article's picture if Commons can attribute it; return path and attribution.

    The ``_THUMB_WIDTH`` thumbnail of the original is tried first.  If
    Wikimedia does not serve it (an original narrower than that, a file type
    named otherwise, a rate limit or a server error for that rendering), the
    thumbnail the article names is taken instead.

    Raises:
        WikiUnreachableError: No candidate came through and at least one
            failed for now (no answer, a server error, a rate limit).
    """
    original_url = source_data.get("original_image_url")
    if not _is_commons(original_url):
        if original_url:
            log.info("wiki_image_not_on_commons", url=original_url)
        return None
    attribution = await fetch_commons_attribution(str(original_url))
    if attribution is None:
        return None

    unavailable: WikiUnreachableError | None = None
    for download_url in _download_candidates(source_data):
        image_path = str(_WIKI_IMG_DIR / f"{species_id}{_stored_suffix(download_url)}")
        dest = workspace_dir / image_path
        if dest.exists() and not force:
            return image_path, attribution
        try:
            if await _download_image(download_url, dest):
                return image_path, attribution
        except WikiUnreachableError as exc:
            # Not now for this rendering: the next candidate may be cached
            log.info("wiki_image_unavailable", url=download_url, error=str(exc))
            unavailable = exc
    if unavailable is not None:
        raise unavailable
    log.warning("wiki_image_failed", species=species_id)
    return None


async def labels_to_enrich(analyzer: str) -> list[str]:
    """Labels of the analyzer's species that still lack a description or a picture.

    One short snapshot read (no write lock).  Sound classes that are not
    species are left out.
    """
    async with get_read_session() as session:
        rows = (
            await session.execute(
                select(Species.label, Species.descriptions, Species.image_path)
                .where(
                    Species.analyzer == analyzer,
                    Species.category.not_in(sorted(NON_SPECIES_CATEGORIES)),
                )
                .order_by(Species.label)
            )
        ).all()

    def described(descriptions: Any) -> bool:
        return isinstance(descriptions, dict) and bool(
            descriptions.get("en") or descriptions.get("de")
        )

    return [
        label
        for label, descriptions, image_path in rows
        if not image_path or not described(descriptions)
    ]


async def enrich_if_needed(
    label: str,
    workspace_dir: Path,
    *,
    analyzer: str,
    species_id_of: SpeciesIdOf | None = None,
    species_id: str | None = None,
    force: bool = False,
) -> WikiEnrichmentResult:
    """Fetch Wikipedia data for a species if not already cached.

    This is the main entry point. It:
    1. Reads the ``species`` row of the label in a short transaction; without
       one there is nothing to enrich.  The article is looked up by the row's
       scientific name
    2. Returns what is cached if the row is complete, is a sound class that
       is not a species, or was looked up recently
    3. Otherwise (or with force=True), with no transaction open: fetches the
       EN and DE summaries, reads the picture's attribution from Commons and
       downloads it (960 px) to the workspace
    4. Writes descriptions, their sources and the picture with its
       attribution in a second short transaction

    Args:
        label: Detection label as the analyzer stores it (e.g.
            'Turdus merula_Eurasian Blackbird', 'Pipistrellus pipistrellus')
        workspace_dir: Absolute path to the analyzer's workspace (/data/birdnet)
        analyzer: Analyzer the label belongs to ('birdnet', 'bats')
        species_id_of: Optional mapping of a label to its ``species.id``
            (used by legacy per-analyzer worker tasks). When omitted along with
            *species_id*, the row is looked up directly by ``(analyzer, label)``.
        species_id: Optional explicit ``species.id`` to look up directly.
        force: If True, re-fetch even if cached, skipped or looked up recently

    Returns:
        WikiEnrichmentResult with what the row now holds.

    Raises:
        WikiUnreachableError: Wikimedia gave no usable answer for now (no
            answer, a server error, a rate limit).  The lookup does not count:
            the next call asks again.  If the summaries came through and only
            Commons or the picture failed, their descriptions are written
            first; otherwise nothing is written.
    """
    if species_id is not None:
        lookup_filter = Species.id == species_id
    elif species_id_of is not None:
        # By id, not by label: another label set may spell the
        # common name of the same species differently
        lookup_filter = Species.id == species_id_of(label)
    else:
        lookup_filter = Species.label == label

    # 1. Read the species row; the session closes before any network call
    async with get_session() as session:
        species = (
            (
                await session.execute(
                    select(Species).where(Species.analyzer == analyzer, lookup_filter)
                )
            )
            .scalars()
            .first()
        )

    if species is None:
        log.warning("wiki_no_species_record", label=label, analyzer=analyzer)
        return WikiEnrichmentResult()

    # The article's title: the row's scientific name, whatever the label holds
    scientific_name = str(species.scientific_name).strip()
    result = _cached(species, workspace_dir, scientific_name)

    if not force:
        if not is_species(species.category):
            # A sound class such as an engine or speech: no article describes it
            result.settled = True
            return result

        has_description = bool(result.descriptions.get("en") or result.descriptions.get("de"))
        if has_description and result.image_path:
            log.debug("wiki_cache_hit", species=scientific_name)
            result.settled = True
            return result

        if time.monotonic() < _next_attempt.get(species.id, 0.0):
            return result

    # 2. Network, with no database transaction open
    log.info("wiki_fetching", species=scientific_name)
    outcomes = await asyncio.gather(
        fetch_wiki_summary(scientific_name, "en"),
        fetch_wiki_summary(scientific_name, "de"),
        return_exceptions=True,
    )
    by_lang: dict[str, dict[str, Any] | None] = {}
    for lang, outcome in zip(("en", "de"), outcomes, strict=True):
        if isinstance(outcome, BaseException):
            # Unreachable (or broken): nothing is written, and the retry
            # interval does not start, so the next call asks again
            raise outcome
        by_lang[lang] = outcome
    # Wikipedia answered: from here on this counts as a lookup
    _next_attempt[species.id] = time.monotonic() + RETRY_INTERVAL_S
    await asyncio.sleep(_MIN_REQUEST_INTERVAL_S)  # be polite to the API

    descriptions: dict[str, str] = {}
    sources: dict[str, dict[str, str]] = {}
    for lang, data in by_lang.items():
        if not data:
            continue
        # Checked here as well: this is where the URL is stored
        page_url = _http_url(data.get("wiki_page_url"))
        if page_url:
            result.wiki_urls[lang] = page_url
        if data.get("extract") and page_url:
            descriptions[lang] = data["extract"]
            sources[lang] = {
                "url": page_url,
                "license": TEXT_LICENSE,
                "license_url": TEXT_LICENSE_URL,
            }

    source_data = by_lang["en"] or by_lang["de"]
    picture = None
    unavailable: WikiUnreachableError | None = None
    if source_data:
        try:
            picture = await _fetch_picture(source_data, species.id, workspace_dir, force)
        except WikiUnreachableError as exc:
            # Commons or the picture server failed for now: keep what the
            # summaries gave, and do not count the lookup, so the caller backs
            # off and the next call asks again
            unavailable = exc
            _next_attempt.pop(species.id, None)

    # 3. Write what was found in one short transaction
    values: dict[str, Any] = {}
    if descriptions:
        # Merged per language: one that gave no answer this time (429, server
        # error) keeps the description and the source stored earlier
        result.descriptions = {**result.descriptions, **descriptions}
        result.description_sources = {**result.description_sources, **sources}
        values["descriptions"] = result.descriptions
        values["description_sources"] = result.description_sources
    if picture is not None:
        image_path, attribution = picture
        values.update(
            image_path=image_path,
            image_source=attribution.page_url,
            image_author=attribution.author,
            image_license=attribution.license,
            image_license_url=attribution.license_url,
        )
        result.image_path = image_path
        result.image_source = attribution.page_url
        result.image_author = attribution.author
        result.image_license = attribution.license
        result.image_license_url = attribution.license_url
    if values:
        async with get_session() as session:
            await session.execute(
                update(Species)
                .where(Species.id == species.id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
        log.info("wiki_species_updated", species=scientific_name)

    if unavailable is not None:
        raise unavailable

    result.settled = bool(
        (result.descriptions.get("en") or result.descriptions.get("de")) and result.image_path
    )
    return result
