"""The Crossref lane: DOI records whose registered publication date falls in the window.

Documentation named by design/TRACKD_CONTRACT.md section 6.7:
https://www.crossref.org/documentation/retrieve-metadata/rest-api/ and its
access and filters pages. Not read by this lane's engineer: the build rules
for this step forbid contacting any outside service, the documentation site
included. The names below therefore follow the contract, whose research read
them on 2026-12-16 ([R]) or did not ([U]):

- [R] the parameters ``query``, ``filter``, ``rows`` and ``select``; the
  filters ``from-pub-date`` and ``until-pub-date``, whose ranges include both
  ends; that some abstracts belong to publishers (so none is ever kept).
- [U] the field names in ``SELECT`` (``DOI``, ``title``, ``published``,
  ``issued``, ``type``), the answer's shape ``{"message": {"items": [...]}}``
  and each item's ``date-parts``. The operator's first live call through
  ``pastsearch lane-check`` settles them.

One search is at most one GET of ``WORKS_URL`` through ``app.net`` (kind
``other``, no redirect followed), sent while holding the module's
``_REQUEST_LOCK``, so this install keeps one connection to Crossref. ``Net``
paces ``api.crossref.org`` at ``cfg.crossref_per_second`` (one request every
2 seconds by default) and counts the daily ``crossref`` counter (500 a day by
default). No ``mailto`` is sent: the pace suits Crossref's public pool.

A hit is a pointer to a DOI (``https://doi.org/<DOI>``) with the work's title,
its type and the publication date Crossref registered for it, in
``extra["item_date"]`` with ``extra["item_date_kind"] == "published"``. It is
never an evidence date, a capture or a dateline: no archived copy is
involved, the period label is U and the timeline does not place the hit.

This module must never send more than one request per search, never follow a
redirect, never request an address found in an answer, never copy an author,
editor or abstract, never log, and never put an exception's text, an address
or the query into a reason or a note.
"""

from __future__ import annotations

import re
import threading
import urllib.parse
from typing import TYPE_CHECKING, Any

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    Window,
    check_search_args,
    result_from_exception,
)
from pastsearch.lanes import remote_common
from pastsearch.lanes.remote_common import (
    BLOCK_HOLD_S,
    BUSY_HOLD_S,
    REASON_BLOCKED,
    REASON_BUSY,
    REASON_FIRST_CALL,
    cache_for,
    clean_text,
    first_call_done,
    hold_result,
    item_extra,
    overlaps,
    read_json,
    reason_http,
    reason_unreadable,
    request_key,
    source_date,
    window_days,
)
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "CACHE_TTL_S",
    "DOI_RE",
    "HOST",
    "ITEM_DATE_KIND",
    "NOTES",
    "PAGE_MAX",
    "SELECT",
    "SERVICE",
    "WORKS_URL",
    "CrossrefLane",
]

WORKS_URL = "https://api.crossref.org/works"
HOST = "api.crossref.org"
SERVICE = "Crossref"
# The most rows one search asks for.
PAGE_MAX = 20
# The fields asked for [U]: no abstract, no author, no editor.
SELECT = "DOI,title,published,issued,type"
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Crossref: dates are publication dates registered with each DOI; no archived copy is involved",
    ),
]
# How long an answer is kept in the App's in-memory lane cache.
CACHE_TTL_S = remote_common.CACHE_TTL_S
# What kind of date an item date is (remote_common.ITEM_DATE_KINDS).
ITEM_DATE_KIND = "published"
# A bare DOI as Crossref registers it.
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
# The address every hit points at; the DOI is appended, escaped where it must be.
DOI_ADDRESS = "https://doi.org/"

# One connection: only the request itself is sent while holding this lock.
_REQUEST_LOCK = threading.Lock()

# Characters a DOI may keep bare in the address: RFC 3986 path characters.
# Everything else ("#", "?", "%", quotes, angle brackets, spaces, non-ASCII)
# is percent-encoded, so the address names the same DOI the record gave.
_DOI_PATH_SAFE = "/:@!$&'()*+,;=-._~"
_MAX_TYPE_CHARS = 100


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: query, filter (when the window has a bound), rows, select.

    ``filter`` joins with ``","`` whichever exist of ``from-pub-date:<from>``
    and ``until-pub-date:<to>``, the window's days as ``YYYY-MM-DD``.
    ``rows`` is ``min(count, PAGE_MAX)``.
    """
    start, end = window_days(window)
    filters: list[str] = []
    if start is not None:
        filters.append(f"from-pub-date:{start}")
    if end is not None:
        filters.append(f"until-pub-date:{end}")
    params: list[tuple[str, str]] = [("query", text)]
    if filters:
        params.append(("filter", ",".join(filters)))
    params.append(("rows", str(min(count, PAGE_MAX))))
    params.append(("select", SELECT))
    return params


def _doi(value: object) -> str | None:
    """``value`` stripped when it is a bare DOI (``DOI_RE``) without a ``.`` or ``..`` path segment."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not DOI_RE.fullmatch(text):
        return None
    if any(segment in (".", "..") for segment in text.split("/")):
        return None  # the address would resolve to another DOI
    return text


def _doi_url(doi: str) -> str:
    """The doi.org address of ``doi``; characters that cannot stand bare in a path are escaped."""
    return DOI_ADDRESS + urllib.parse.quote(doi, safe=_DOI_PATH_SAFE)


def _title(value: object) -> str | None:
    """``clean_text`` of the first item of a ``title`` list; None for anything else."""
    if not isinstance(value, list) or not value:
        return None
    return clean_text(value[0])


def _date_parts(value: object) -> str | None:
    """The date of the first ``date-parts`` entry of a Crossref date, at its precision.

    ``{"date-parts": [[y]]}`` gives ``"YYYY"``, ``[[y, m]]`` ``"YYYY-MM"`` and
    ``[[y, m, d]]`` ``"YYYY-MM-DD"``, each checked with ``source_date`` (so an
    impossible date gives None and a ``0`` month or day is dropped). Anything
    else (no entry, a null, a bool, text, a fourth part) gives None.
    """
    if not isinstance(value, dict):
        return None
    parts = value.get("date-parts")
    if not isinstance(parts, list) or not parts:
        return None
    first = parts[0]
    if not isinstance(first, list) or not 1 <= len(first) <= 3:
        return None
    for part in first:
        if isinstance(part, bool) or not isinstance(part, int):
            return None
    year, rest = first[0], first[1:]
    if not 1 <= year <= 9999 or any(not 0 <= part <= 99 for part in rest):
        return None
    text = f"{year:04d}" + "".join(f"-{part:02d}" for part in rest)
    return source_date(text)


def _item_date(item: dict[str, Any]) -> str | None:
    """The date of ``published``, else of ``issued`` (``_date_parts``); None when neither is readable."""
    return _date_parts(item.get("published")) or _date_parts(item.get("issued"))


def _item_type(value: object) -> str | None:
    """A ``type`` value: short text without whitespace inside, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_TYPE_CHARS or any(char.isspace() for char in text):
        return None
    return text


class CrossrefLane:
    """The ``crossref`` search lane (source id ``crossref``; remote; key-free; one connection).

    Built with the app (``CrossrefLane(app)``); the constructor only keeps it.
    """

    name = "crossref"
    source_id = "crossref"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may run now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_crossref`` is off;
        ``(False, REASON_FIRST_CALL)`` until the operator's first live call
        through ``pastsearch lane-check`` is recorded; else ``(True, "")``.
        Licence and mode are ``lanes.build``'s business. Sends nothing.
        """
        if not app.cfg.enable_crossref:
            return False, REASON_DISABLED
        if not first_call_done(app, self.name):
            return False, REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Crossref's works that match ``query`` and were published in the window, in its order.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        When ``available`` refuses: ``not_enabled`` with its reason, nothing
        sent. Otherwise the App's lane cache answers an identical search
        (same query, window and limit) made in the last ``CACHE_TTL_S``
        seconds; else exactly one request, ``GET WORKS_URL`` with
        ``_params`` (``query``, ``filter`` when the window has a bound,
        ``rows`` ``min(limit, 20)``, ``select`` ``SELECT``), no redirect
        followed, while holding ``_REQUEST_LOCK``.

        Statuses: a ``PastsearchError`` from ``app.net`` gives
        ``result_from_exception``; a 403 holds ``api.crossref.org`` for an
        hour (``upstream_cooldown``, ``REASON_BLOCKED``); a 503 holds it for
        900 s (``REASON_BUSY``); any other status but 200, every 3xx
        included, gives ``error`` with ``reason_http(SERVICE, code)``; a 200
        whose body is not ``{"message": {"items": [...]}}`` gives ``error``
        with ``reason_unreadable(SERVICE)``.

        Each item at place ``i`` of the ``n`` items becomes ``Hit(page=Page(
        "https://doi.org/" + DOI, title=clean_text(title[0]), snippet=None,
        source="crossref", date_basis="unknown"), lane="crossref", score=(n -
        i) / n, extra={"doi": DOI, "item_type": type, **item_extra(date,
        "published")})``. The date is that of ``published``, else ``issued``.
        An item without a valid DOI, or one whose date does not overlap a
        window with a bound (an undated item included), is dropped. Hits are
        de-duplicated by ``url_key`` (the first wins), at most ``limit``. The
        result is ``searched`` with the window's pair and ``NOTES``, and only
        such a result is cached. Never raises for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count)
        key = request_key(self.name, WORKS_URL, params, pair, count)
        cache = cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            with _REQUEST_LOCK:
                response = app.net.get(
                    WORKS_URL, params=params, kind="other", follow_redirects=False
                )
        except PastsearchError as exc:
            return result_from_exception(exc)
        code = response.status_code
        if code == 403:
            return hold_result(app, HOST, BLOCK_HOLD_S, REASON_BLOCKED)
        if code == 503:
            return hold_result(app, HOST, BUSY_HOLD_S, REASON_BUSY)
        if code != 200:
            return LaneResult([], "error", reason_http(SERVICE, code))
        items = _items(read_json(response))
        if items is None:
            return LaneResult([], "error", reason_unreadable(SERVICE))
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(items)
        for position, item in enumerate(items):
            if len(hits) == count:
                break
            hit = _hit(item, window, (total - position) / total)
            if hit is None:
                continue
            seen_key = url_key(hit.page.url)
            if seen_key in seen:
                continue
            seen.add(seen_key)
            hits.append(hit)
        result = LaneResult(hits, "searched", window=pair, notes=list(NOTES))
        cache.put(key, result, CACHE_TTL_S)
        return result


def _items(data: object) -> list[object] | None:
    """The ``message.items`` list of an answer; None when the answer does not have that shape."""
    if not isinstance(data, dict):
        return None
    message = data.get("message")
    if not isinstance(message, dict):
        return None
    items = message.get("items")
    if not isinstance(items, list):
        return None
    return items


def _hit(item: object, window: Window, score: float) -> Hit | None:
    """The hit of one answer item, or None when the item is dropped (never raises)."""
    if not isinstance(item, dict):
        return None
    doi = _doi(item.get("DOI"))
    if doi is None:
        return None
    date_text = _item_date(item)
    if not overlaps(window, date_text):
        return None
    url = _doi_url(doi)
    extra: dict[str, Any] = {"doi": doi}
    item_type = _item_type(item.get("type"))
    if item_type is not None:
        extra["item_type"] = item_type
    extra.update(item_extra(date_text, ITEM_DATE_KIND))
    # Every value below is text this module checked or built, so Page and Hit
    # raise only for a programming error (the source not registered), which
    # must stay loud.
    page = Page(
        url,
        host_of(url),
        title=_title(item.get("title")),
        snippet=None,
        source="crossref",
        capture_ts=None,
        dateline=None,
        date_basis="unknown",
        replay_url=None,
        digest=None,
    )
    return Hit(
        page=page,
        lane="crossref",
        score=score,
        evidence_date=None,
        evidence_basis=None,
        evidence_count=0,
        extra=extra,
    )
