"""The MusicBrainz lane: release groups first issued in the window (MusicBrainz Web Service v2).

Documentation: https://musicbrainz.org/doc/MusicBrainz_API/Search and
https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting. Not re-read for this
module: the build rules for this lane forbid any request to musicbrainz.org,
so the module is coded to the Track D contract (section 6.11) and its ``[U]``
items stay open until the operator's first live call (``pastsearch
lane-check``) settles them. Read by the research on 2026-12-16 ``[R]``: the
search address ``/ws/2/{type}``, the parameters ``query``, ``fmt=json``,
``limit`` (1 to 100) and ``offset``, the ``firstreleasedate`` field of a
release group written like ``1980-01-22``, and a 503 as the service's answer
to a client over its rate. Unconfirmed ``[U]``: the Lucene range form
``firstreleasedate:[lo TO hi]`` with ``*`` for an open side, and the answer's
names (``release-groups``, ``id``, ``title``, ``first-release-date``,
``primary-type``).

One search is at most one GET of ``SEARCH_URL`` through ``app.net`` (kind
``other``, redirects never followed), sent while holding ``_REQUEST_LOCK``
(the service allows one connection), paced by the ``musicbrainz`` group (one
request every 2 seconds by default) and counted on the ``musicbrainz`` daily
counter (300 a day). The service requires a reachable contact in the
User-Agent, so the lane stays off while the operator's contact is the
placeholder. A ``searched`` result is kept in memory for ``CACHE_TTL_S``.

Every hit points at MusicBrainz's own page for a release group, with its title
and its first-release date in ``extra["item_date"]`` (kind ``released``). It
is a catalogue record, never a capture: no capture time, no dateline, no
evidence date, and its period label is U.

This module must never send more than one request per search, never retry,
never follow a redirect, never request an address found in an answer, never
copy ``artist-credit`` or any other name into a hit, and never put the text of
an exception, an address or the query into a reason or a note.
"""

from __future__ import annotations

import re
import threading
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
    "HOST",
    "NOTES",
    "PAGE_MAX",
    "SEARCH_URL",
    "SERVICE",
    "MusicBrainzLane",
]

SEARCH_URL = "https://musicbrainz.org/ws/2/release-group"
HOST = "musicbrainz.org"
SERVICE = "MusicBrainz"
# The service's own ceiling of results per request [R: limit 1 to 100].
PAGE_MAX = 100
# Lane answers are kept 24 hours, in memory only.
CACHE_TTL_S = rc.CACHE_TTL_S
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "MusicBrainz: dates are first-release dates from its database; "
        "no archived copy is involved",
    )
]
# The service allows one connection at a time: every request is sent holding this lock.
_REQUEST_LOCK = threading.Lock()

_ITEM_DATE_KIND = "released"
_PAGE_PREFIX = "https://musicbrainz.org/release-group/"
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Lucene's special characters, each escaped with a backslash.
_SPECIAL = frozenset('+-&|!(){}[]^"~*?:\\/')


def _escape(text: str) -> str:
    """``text`` with a backslash before each Lucene special character.

    The characters are ``+ - & | ! ( ) { } [ ] ^ " ~ * ? : \\ /``; each one is
    escaped on its own, so ``&&`` becomes ``\\&\\&``.
    """
    return "".join("\\" + char if char in _SPECIAL else char for char in text)


def _lucene(text: str, window: Window) -> str:
    """The ``query`` value: ``(escaped words)``, plus the first-release range when the window has a bound.

    The range is `` AND firstreleasedate:[lo TO hi]`` with ``lo`` and ``hi``
    the window's days as ``YYYY-MM-DD``, ``*`` for an open side.
    """
    query = "(" + _escape(text) + ")"
    if window.is_open:
        return query
    days = window.to_dict()
    low = days["from"] or "*"
    high = days["to"] or "*"
    return f"{query} AND firstreleasedate:[{low} TO {high}]"


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: query, fmt, limit (capped at ``PAGE_MAX``), offset."""
    return [
        ("query", _lucene(text, window)),
        ("fmt", "json"),
        ("limit", str(min(count, PAGE_MAX))),
        ("offset", "0"),
    ]


def _hit(item: object, window: Window, score: float) -> Hit | None:
    """The hit of one release group of the answer, or None when it is dropped.

    Dropped: an item that is not an object, one whose ``id`` is not a
    lower-case UUID, one whose first-release date is outside the window, and,
    when the window has a bound, one with no readable first-release date.
    """
    if not isinstance(item, dict):
        return None
    ident = item.get("id")
    if not isinstance(ident, str) or not _UUID_RE.fullmatch(ident):
        return None
    url = _PAGE_PREFIX + ident
    item_date = rc.source_date(item.get("first-release-date"))
    if not rc.overlaps(window, item_date):
        return None
    page = Page(
        url,
        host_of(url),
        title=rc.clean_text(item.get("title")),
        snippet=None,
        source="musicbrainz",
        capture_ts=None,
        dateline=None,
        date_basis="unknown",
        replay_url=None,
        digest=None,
    )
    extra: dict[str, Any] = {}
    item_type = rc.clean_text(item.get("primary-type"))
    if item_type is not None:
        extra["item_type"] = item_type
    extra.update(rc.item_extra(item_date, _ITEM_DATE_KIND))
    return Hit(
        page=page,
        lane="musicbrainz",
        score=score,
        evidence_date=None,
        evidence_basis=None,
        evidence_count=0,
        extra=extra,
    )


class MusicBrainzLane:
    """The ``musicbrainz`` search lane (source id ``musicbrainz``; remote, key-free, needs a contact).

    Built with the app (``MusicBrainzLane(app)``); the constructor only keeps it.
    """

    name = "musicbrainz"
    source_id = "musicbrainz"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may send a request now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_musicbrainz`` is off;
        ``(False, REASON_NO_CONTACT)`` while the operator's contact is the
        placeholder (MusicBrainz requires a reachable contact in the
        User-Agent); ``(False, REASON_FIRST_CALL)`` until the operator's first
        live call has been recorded; else ``(True, "")``. Sends nothing.
        """
        if not app.cfg.enable_musicbrainz:
            return False, REASON_DISABLED
        if not rc.contact_ready(app):
            return False, rc.REASON_NO_CONTACT
        if not rc.first_call_done(app, self.name):
            return False, rc.REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """MusicBrainz release groups matching ``query`` whose first release falls in the window.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        When ``available`` refuses: ``not_enabled`` with its reason and no
        request. Otherwise the cache of this App answers a search made in the
        last ``CACHE_TTL_S`` seconds with the same words, window and limit;
        else exactly one request, ``GET SEARCH_URL`` with the parameters
        ``query, fmt, limit, offset`` in that order (``query`` the escaped
        words in brackets plus `` AND firstreleasedate:[lo TO hi]`` when the
        window has a bound; ``limit`` ``min(limit, 100)``), sent while holding
        ``_REQUEST_LOCK``, with redirects never followed.

        Each release group whose ``id`` is a lower-case UUID becomes a hit on
        ``https://musicbrainz.org/release-group/<id>`` with ``title``
        cleaned, no snippet, ``score`` ``(n - i) / n`` by its place ``i`` among
        the ``n`` items of the answer, and ``extra`` holding ``item_type``
        (``primary-type``) and, when the first-release date is readable, the
        item date of kind ``released`` at the precision given. Every item is
        re-checked against the window; with a bound, an undated item is
        dropped. Hits keep the answer's order, are de-duplicated by
        ``url_key`` (first wins) and number at most ``limit``. The result is
        ``searched`` with the window pair and ``NOTES``, and is cached.

        A ``PastsearchError`` from ``app.net`` becomes
        ``result_from_exception``. HTTP 503 holds musicbrainz.org for 900 s
        (``upstream_cooldown``, ``REASON_BUSY``); 403 holds it for an hour
        (``upstream_cooldown``, ``REASON_BLOCKED``); any other status but 200,
        every 3xx included, gives ``error`` with ``reason_http``; an answer
        that is not the expected JSON gives ``error`` with
        ``reason_unreadable``. Results other than ``searched`` are not cached.
        Never raises for the answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        days = window.to_dict()
        pair = (days["from"], days["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count)
        key = rc.request_key(self.name, SEARCH_URL, params, pair, count)
        cache = rc.cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            with _REQUEST_LOCK:
                response = app.net.get(
                    SEARCH_URL, params=params, kind="other", follow_redirects=False
                )
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 503:
            return rc.hold_result(app, HOST, rc.BUSY_HOLD_S, rc.REASON_BUSY)
        if status == 403:
            return rc.hold_result(app, HOST, rc.BLOCK_HOLD_S, rc.REASON_BLOCKED)
        if status != 200:
            return LaneResult([], "error", rc.reason_http(SERVICE, status))
        data = rc.read_json(response)
        items = data.get("release-groups") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return LaneResult([], "error", rc.reason_unreadable(SERVICE))
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(items)
        for position, item in enumerate(items):
            if len(hits) == count:
                break
            hit = _hit(item, window, (total - position) / total)
            if hit is None:
                continue
            address = url_key(hit.page.url)
            if address in seen:
                continue
            seen.add(address)
            hits.append(hit)
        result = LaneResult(hits, "searched", window=pair, notes=list(NOTES))
        cache.put(key, result, CACHE_TTL_S)
        return result
