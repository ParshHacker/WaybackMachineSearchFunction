"""The Open Library lane: books first published in the window, from Open Library's search.json.

Open Library is a service of the Internet Archive. One search is one GET of
``https://openlibrary.org/search.json`` through ``app.net`` (kind ``other``,
``follow_redirects=False``), which paces the ``openlibrary`` group (one
request every 2 seconds by default, never faster than one a second), spends
the daily ``openlibrary`` counter (300 a day) and holds the host after a 429.
Answers are kept 24 hours in the App's in-memory lane cache
(``remote_common.cache_for``), never on disk. The lane never retries, never
opens a request budget, never follows a redirect and never lets a
``PastsearchError`` out: a refusal or failure becomes a ``LaneResult`` with
no hits.

A hit is a pointer to Open Library's own record of a work
(``https://openlibrary.org/works/OL...W``), with the work's title and, in
``extra["item_date"]`` (kind ``first_published``), the first-publication year
the catalogue records. It is not a capture of a web page: no capture time, no
dateline, no evidence date, a period label of U, and it never counts as
period evidence. When the catalogue names an Internet Archive scan of the
work (``ia``), ``extra["archive_item"]`` holds the Archive's details address
for it. That address is built from a checked identifier and is never fetched.

Local mode only. Open Library's API page (https://openlibrary.org/developers/api)
offers the APIs for book discovery and says they are not meant as a data
backend for third-party services; a shared server answering other people's
questions would be one. ``sources.json`` sets ``serve_shared: false``, so
``lanes.build`` refuses this lane in shared mode.

Documentation (design/TRACKD_CONTRACT.md section 6.1):
https://openlibrary.org/dev/docs/api/search and
https://openlibrary.org/search/howto; terms on
https://openlibrary.org/developers/api. The engineer of this lane did not
read these pages: the build rules for this step forbade any call to an
outside service, documentation pages included. The lane is coded to the
contract, and these items stay unconfirmed until the operator's first live
call (``pastsearch lane-check``) or a reading of the pages settles them: an
open side of the year range written ``*`` for ``first_publish_year``;
whether the range bounds are inclusive (every item is re-checked against
the window here either way); the ceiling of 50 results a request; the names
``key`` and ``public_scan_b`` in ``FIELDS``; the answer's ``docs`` list; the
work key form ``/works/OL<digits>W``; and the details address form
``https://archive.org/details/<identifier>``.

This module must never send more than one request per search, never send
anything to archive.org or to any address found in an answer, never copy an
author or any other field of the answer beyond those listed in
``OpenLibraryLane.search`` into a hit, and never put the text of an
exception, a URL or the query into a reason or a note.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    Window,
    check_search_args,
    result_from_exception,
)
from pastsearch.lanes import remote_common as rc
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "CACHE_TTL_S",
    "FIELDS",
    "HOST",
    "NOTES",
    "PAGE_MAX",
    "SEARCH_URL",
    "SERVICE",
    "OpenLibraryLane",
]

SEARCH_URL = "https://openlibrary.org/search.json"
HOST = "openlibrary.org"
SERVICE = "Open Library"
# The only fields asked for; author fields are never requested.
FIELDS = "key,title,first_publish_year,edition_count,ia,public_scan_b"
# The most results one request asks for.
PAGE_MAX = 50
# The notes every searched result carries, in this order.
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Open Library: dates are first-publication years from its catalogue; "
        "no archived copy is involved",
    ),
    (
        "licence",
        "Open Library results are for the operator only: its API page says the APIs "
        "are not meant as a data backend for third-party services",
    ),
]
# Answers are kept this long in the App's in-memory lane cache.
CACHE_TTL_S = rc.CACHE_TTL_S

_ITEM_DATE_KIND = "first_published"
_SITE = "https://openlibrary.org"
_ARCHIVE_DETAILS = "https://archive.org/details/"
_WORK_KEY_RE = re.compile(r"/works/OL[0-9]+W")
_IA_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _q(text: str, window: Window) -> str:
    """The ``q`` parameter: the text alone for an open window, else the text and a year range.

    ``f"{text} first_publish_year:[{lo} TO {hi}]"``, ``lo`` and ``hi`` the
    window's start and end years, ``*`` for an open side.
    """
    if window.is_open:
        return text
    low, high = rc.window_years(window)
    lo = "*" if low is None else str(low)
    hi = "*" if high is None else str(high)
    return f"{text} first_publish_year:[{lo} TO {hi}]"


def _params(text: str, window: Window, limit: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: ``q``, ``fields``, ``limit`` (``min(limit, PAGE_MAX)``)."""
    return [("q", _q(text, window)), ("fields", FIELDS), ("limit", str(min(limit, PAGE_MAX)))]


def _work_url(value: object) -> str | None:
    """``https://openlibrary.org`` plus ``value`` when it is a work key ``/works/OL<digits>W``."""
    if not isinstance(value, str) or not _WORK_KEY_RE.fullmatch(value):
        return None
    return _SITE + value


def _archive_item(value: object) -> str | None:
    """The Archive's details address of the first identifier of ``ia``, when it is a valid one.

    ``ia`` must be a list whose first item matches
    ``^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$``; anything else gives None. The
    address is built here and never requested.
    """
    if not isinstance(value, list) or not value:
        return None
    first = value[0]
    if not isinstance(first, str) or not _IA_ID_RE.fullmatch(first):
        return None
    return _ARCHIVE_DETAILS + first


def _extra(doc: dict[str, Any], item_date: str | None) -> dict[str, Any]:
    """The hit's ``extra``: only ``edition_count``, ``public_scan``, ``archive_item`` and the item date."""
    extra: dict[str, Any] = {}
    editions = doc.get("edition_count")
    if isinstance(editions, int) and not isinstance(editions, bool) and editions >= 0:
        extra["edition_count"] = editions
    public_scan = doc.get("public_scan_b")
    if isinstance(public_scan, bool):
        extra["public_scan"] = public_scan
    archive_item = _archive_item(doc.get("ia"))
    if archive_item is not None:
        extra["archive_item"] = archive_item
    extra.update(rc.item_extra(item_date, _ITEM_DATE_KIND))
    return extra


def _hit(doc: object, window: Window, score: float) -> Hit | None:
    """The hit of one ``docs`` item, or None when the item is dropped.

    Dropped: an item that is not an object, has no valid work key, or whose
    first-publication year does not overlap a window with a bound (an item
    with no readable year is dropped then, and kept for an open window).
    """
    if not isinstance(doc, dict):
        return None
    url = _work_url(doc.get("key"))
    if url is None:
        return None
    item_date = rc.source_date(doc.get("first_publish_year"))
    if not rc.overlaps(window, item_date):
        return None
    page = Page(
        url,
        host_of(url),
        title=rc.clean_text(doc.get("title")),
        snippet=None,
        source="openlibrary",
        capture_ts=None,
        dateline=None,
        date_basis="unknown",
        replay_url=None,
        digest=None,
    )
    return Hit(
        page=page,
        lane="openlibrary",
        score=score,
        evidence_date=None,
        evidence_basis=None,
        evidence_count=0,
        extra=_extra(doc, item_date),
    )


class OpenLibraryLane:
    """The ``openlibrary`` search lane (source id ``openlibrary``; remote; local mode only).

    Built with the app (``OpenLibraryLane(app)``); the constructor only keeps it.
    """

    name = "openlibrary"
    source_id = "openlibrary"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may send its request now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_openlibrary`` is off (or
        the configuration does not know it yet); ``(False,
        remote_common.REASON_FIRST_CALL)`` until the operator's first live call
        has been recorded; else ``(True, "")``. Licence and mode are
        ``lanes.build``'s business.
        """
        if not getattr(app.cfg, "enable_openlibrary", False):
            return False, REASON_DISABLED
        if not rc.first_call_done(app, self.name):
            return False, rc.REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Open Library works matching ``query`` first published in the window, in its order.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        When ``available`` refuses, ``not_enabled`` with its reason and no
        request. A search already answered in the last ``CACHE_TTL_S`` seconds
        (same text, window and limit) is answered from the cache with no
        request. Otherwise exactly one request: ``GET SEARCH_URL`` with
        ``q``, ``fields`` (``FIELDS``) and ``limit`` (``min(limit, PAGE_MAX)``)
        in that order, ``q`` being the text for an open window, else
        ``"<text> first_publish_year:[<lo> TO <hi>]"`` with the window's years
        and ``*`` for an open side.

        Each object of the answer's ``docs`` list whose ``key`` is a work key
        ``/works/OL<digits>W`` becomes ``Hit(page=Page("https://openlibrary.org"
        + key, "openlibrary.org", title=clean_text(title), snippet=None,
        source="openlibrary", date_basis="unknown"), lane="openlibrary",
        score=(n - i) / n)``, ``i`` its place and ``n`` the number of items,
        with no capture, dateline, replay link or evidence date. ``extra``
        holds ``edition_count`` (a whole number >= 0), ``public_scan`` (from a
        bool ``public_scan_b``), ``archive_item`` (built from a valid first
        ``ia`` identifier, never fetched) and, when ``first_publish_year`` is
        readable, ``item_date`` with ``item_date_kind`` ``"first_published"``.
        No author or other field is copied. Every item is re-checked against
        the window (a year cut by a bound overlaps it); with a bound, an item
        with no readable year is dropped. Hits are de-duplicated by
        ``url_key`` (the first wins), at most ``limit``; the result carries the
        window's pair of dates and ``NOTES``.

        A ``PastsearchError`` from ``app.net`` (offline, a hold or a 429, the
        daily ``openlibrary`` limit, a time-out, a failed connection) becomes
        ``result_from_exception``. HTTP 403 holds the host for an hour
        (``upstream_cooldown``, ``REASON_BLOCKED``); 503 holds it for 900 s
        (``REASON_BUSY``); any other status but 200, every 3xx included, gives
        ``error`` with ``reason_http``; an answer that is not the expected
        JSON gives ``error`` with ``reason_unreadable``. Only ``searched``
        results are cached. Never raises for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count)
        cache = rc.cache_for(app)
        key = rc.request_key(self.name, SEARCH_URL, params, pair, count)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            response = app.net.get(SEARCH_URL, params=params, kind="other", follow_redirects=False)
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 403:
            return rc.hold_result(app, HOST, rc.BLOCK_HOLD_S, rc.REASON_BLOCKED)
        if status == 503:
            return rc.hold_result(app, HOST, rc.BUSY_HOLD_S, rc.REASON_BUSY)
        if status != 200:
            return LaneResult([], "error", rc.reason_http(SERVICE, status))
        data = rc.read_json(response)
        docs = data.get("docs") if isinstance(data, dict) else None
        if not isinstance(docs, list):
            return LaneResult([], "error", rc.reason_unreadable(SERVICE))
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(docs)
        for position, doc in enumerate(docs):
            if len(hits) == count:
                break
            hit = _hit(doc, window, (total - position) / total)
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
