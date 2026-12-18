"""The Wikisource lane: full-text search of English Wikisource (MediaWiki Action API).

English Wikisource holds transcriptions of historical texts: pamphlets,
letters, almanacs, speeches and the like, typed up by volunteers from
scans. One search is one GET of ``API_URL`` (``list=search``) through
``app.net`` (kind ``other``, redirects never followed), made while holding
the module's ``_REQUEST_LOCK``: the service asks for serial requests, so
this install keeps one connection to it.

What a hit is. A pointer to a Wikisource page whose text matched the
question, with the page's own title and a short excerpt. It is not a
capture of a web page and never claims to be: it has no capture time, no
dateline, no evidence date and no item date (the search gives none), so its
period label is ``U`` and it never counts as period evidence
(design/TRACKD_CONTRACT.md section 5.4).

Dates. The search has no way to limit results to a period, so this lane
applies no window: ``LaneResult.window`` is None, no item is dropped for its
date, and every result carries the ``dates`` note that says so.

Manners. The pace is one request a second at most (group ``wikisource``,
the daily counter ``wikisource``, 300 a day by default). The Wikimedia
rate-limits page gives an identified client 200 requests a minute and no
figure per wiki, so that allowance is treated as one for every Wikimedia
lane of an install together. The services require a User-Agent with a
reachable contact, so the lane stays off while the operator's contact is the
placeholder. After a 200 that took longer than ``SLOW_S`` (1 s) the host is
held for ``PAUSE_S`` (5 s), the wait the robot policy asks for after a slow
request. A 403 holds the host for an hour and a 503 for 15 minutes
(``remote_common.hold_result``); a 429 is held by ``Net`` itself. Nothing is
retried.

Documentation (design/TRACKD_CONTRACT.md section 6.10): the MediaWiki
API:Search page (https://www.mediawiki.org/wiki/API:Search), read by the
contract's reviewer on 2026-12-17 (``list=search`` with ``srsearch``,
``srnamespace``, ``srlimit`` 1 to 500 and ``srprop=snippet``; no way to limit
results by date), the Wikimedia APIs rate-limits page, the User-Agent policy
and the robot policy. This lane's engineer did not read these pages again
and coded to the contract. Still unconfirmed ([U]): the ``formatversion=2``
parameter and the answer's shape ``{"query": {"search": [{"title": ...,
"snippet": ...}, ...]}}``; the operator's first live call settles them.

This module must never send more than one request per search, never follow
a redirect, never send a request to an address found in an answer, never
copy a field of the answer into a hit beyond the title and the snippet (no
person identifier can come in that way), never log, and never put the text
of an exception, an address, or the question into a reason or a note.
"""

from __future__ import annotations

import threading
import urllib.parse
from typing import TYPE_CHECKING

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    check_search_args,
    result_from_exception,
)
from pastsearch.lanes.remote_common import (
    BLOCK_HOLD_S,
    BUSY_HOLD_S,
    REASON_BLOCKED,
    REASON_BUSY,
    REASON_FIRST_CALL,
    REASON_NO_CONTACT,
    cache_for,
    clean_text,
    contact_ready,
    cut_words,
    first_call_done,
    hold_result,
    read_json,
    reason_http,
    reason_unreadable,
    request_key,
)
from pastsearch.lanes.remote_common import CACHE_TTL_S as _COMMON_CACHE_TTL_S
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, url_key

if TYPE_CHECKING:
    import httpx

    from pastsearch.app import App

__all__ = [
    "API_URL",
    "CACHE_TTL_S",
    "HOST",
    "NOTES",
    "PAGE_MAX",
    "PAUSE_S",
    "SERVICE",
    "SLOW_S",
    "WikisourceLane",
]

API_URL = "https://en.wikisource.org/w/api.php"
HOST = "en.wikisource.org"
SERVICE = "Wikisource"
# Results asked for in one request (srlimit allows up to 500; one answer never needs more).
PAGE_MAX = 50
# A 200 that took longer than SLOW_S seconds holds the host for PAUSE_S seconds (robot policy).
SLOW_S = 1.0
PAUSE_S = 5.0
# Lane answers are kept in memory this long (remote_common's default).
CACHE_TTL_S = _COMMON_CACHE_TTL_S
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Wikisource cannot be searched by date: these results are not limited to the period "
        "and carry no date",
    ),
    (
        "attribution",
        "Wikisource texts are under free licences that require attribution; each linked page "
        "names its licence",
    ),
]

_NAME = "wikisource"
_PAGE_PREFIX = "https://en.wikisource.org/wiki/"
# Characters kept as they are in a page address built from a title.
_TITLE_SAFE = "/:_(),'"
# Characters a MediaWiki page title can never hold; a title with one is not a title.
_NOT_IN_TITLE = frozenset("#<>[]|{}")

# One connection to Wikisource per process: held around the request, and nothing else.
_REQUEST_LOCK = threading.Lock()


def _took(response: httpx.Response) -> float:
    """Seconds the exchange took (``response.elapsed``), or 0.0 when httpx has not measured it.

    A module function so tests can replace it; httpx raises ``RuntimeError``
    for ``elapsed`` until the response is closed.
    """
    try:
        return response.elapsed.total_seconds()
    except RuntimeError:
        return 0.0


def _params(text: str, count: int) -> list[tuple[str, str]]:
    """The request's parameters, exactly and in this order (no window: the search has none).

    ``action=query``, ``list=search``, ``srsearch=<text>``, ``srnamespace=0``
    (the main namespace, where the texts are), ``srlimit=min(count,
    PAGE_MAX)``, ``srprop=snippet``, ``format=json``, ``formatversion=2``.
    """
    return [
        ("action", "query"),
        ("list", "search"),
        ("srsearch", text),
        ("srnamespace", "0"),
        ("srlimit", str(min(count, PAGE_MAX))),
        ("srprop", "snippet"),
        ("format", "json"),
        ("formatversion", "2"),
    ]


def _page_url(title: object) -> str | None:
    """The Wikisource page address of a result's ``title``, or None when it is not a page title.

    ``"https://en.wikisource.org/wiki/" + urllib.parse.quote(title.replace(" ",
    "_"), safe="/:_(),'")`` for a title that is text, not blank after strip,
    and holds none of the characters MediaWiki forbids in a title (``#<>[]|{}``
    and control characters). The address is always on ``HOST``.
    """
    if not isinstance(title, str):
        return None
    name = title.strip()
    if not name or any(ch in _NOT_IN_TITLE or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return None
    return _PAGE_PREFIX + urllib.parse.quote(name.replace(" ", "_"), safe=_TITLE_SAFE)


def _results(data: object) -> list[object] | None:
    """``data["query"]["search"]`` when the answer has that shape, else None."""
    if not isinstance(data, dict):
        return None
    query = data.get("query")
    if not isinstance(query, dict):
        return None
    results = query.get("search")
    if not isinstance(results, list):
        return None
    return results


class WikisourceLane:
    """The ``wikisource`` search lane (source id ``wikisource``; remote; needs a contact).

    Built with the app (``WikisourceLane(app)``); the constructor only keeps it.
    """

    name = _NAME
    source_id = _NAME
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may search now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_wikisource`` is off;
        ``(False, REASON_NO_CONTACT)`` while the operator's contact is the
        placeholder (Wikimedia requires a reachable contact in the
        User-Agent); ``(False, REASON_FIRST_CALL)`` until the operator has made
        the first live call (``pastsearch lane-check``); else ``(True, "")``.
        Sends nothing.
        """
        if not app.cfg.enable_wikisource:
            return False, REASON_DISABLED
        if not contact_ready(app):
            return False, REASON_NO_CONTACT
        if not first_call_done(app, _NAME):
            return False, REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Wikisource pages that match ``query``, in the order the search ranks them.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then. The window is
        checked but not applied: the search cannot limit by date, so no item
        is dropped for its date and the result's ``window`` is None.

        When ``available`` refuses: ``not_enabled`` with its reason, nothing
        sent. Otherwise the in-memory cache (``remote_common.cache_for``,
        ``CACHE_TTL_S``) answers a search already made with the same words
        and limit; else exactly one request, ``GET API_URL`` with the
        parameters of ``_params`` (``srlimit`` ``min(limit, PAGE_MAX)``),
        ``kind="other"``, ``follow_redirects=False``, sent while holding
        ``_REQUEST_LOCK``.

        Each result of ``query.search`` whose ``title`` is a page title becomes
        ``Hit(page=Page(<page address>, "en.wikisource.org",
        title=clean_text(title), snippet=cut_words(clean_text(snippet),
        cfg.quote_max_words), source="wikisource", capture_ts=None,
        dateline=None, date_basis="unknown", replay_url=None, digest=None),
        lane="wikisource", score=(n - i) / n, extra={})``, ``i`` being the
        result's place in the answer and ``n`` the number of results; other
        results are skipped. Hits are de-duplicated by ``url_key`` (the first
        wins), at most ``limit``, in the answer's order. A usable answer gives
        ``searched`` with ``notes == NOTES`` and is cached.

        A ``PastsearchError`` from ``app.net`` (offline, a hold or a 429, the
        daily ``wikisource`` limit, a time-out, a failed connection) becomes
        ``result_from_exception``. A 403 gives ``upstream_cooldown`` with
        ``REASON_BLOCKED`` and holds ``HOST`` for an hour; a 503 gives
        ``upstream_cooldown`` with ``REASON_BUSY`` and holds it for 900 s; any
        other status but 200 (every 3xx included) gives ``error`` with
        ``reason_http(SERVICE, code)``. After a 200 that took over ``SLOW_S``
        seconds ``HOST`` is held for ``PAUSE_S`` seconds. A 200 whose body is
        not the expected JSON gives ``error`` with
        ``reason_unreadable(SERVICE)``. Only ``searched`` results are cached.
        Never raises for the remote's answer.
        """
        text, _window, count = check_search_args(query, date_from, date_to, limit)
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=None)
        params = _params(text, count)
        key = request_key(_NAME, API_URL, params, None, count)
        cache = cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            with _REQUEST_LOCK:
                response = app.net.get(API_URL, params=params, kind="other", follow_redirects=False)
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 403:
            return hold_result(app, HOST, BLOCK_HOLD_S, REASON_BLOCKED)
        if status == 503:
            return hold_result(app, HOST, BUSY_HOLD_S, REASON_BUSY)
        if status != 200:
            return LaneResult([], "error", reason_http(SERVICE, status))
        if _took(response) > SLOW_S:
            app.net.hold(HOST, PAUSE_S)
        results = _results(read_json(response))
        if results is None:
            return LaneResult([], "error", reason_unreadable(SERVICE))
        hits = self._hits(results, count)
        result = LaneResult(hits, "searched", window=None, notes=list(NOTES))
        cache.put(key, result, CACHE_TTL_S)
        return result

    def _hits(self, results: list[object], count: int) -> list[Hit]:
        """The hits of the answer's results, in order, de-duplicated by ``url_key``, at most ``count``."""
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(results)
        max_words = self._app.cfg.quote_max_words
        for position, item in enumerate(results):
            if len(hits) == count:
                break
            hit = self._hit(item, (total - position) / total, max_words)
            if hit is None:
                continue
            key = url_key(hit.page.url)
            if not key or key in seen:
                continue
            seen.add(key)
            hits.append(hit)
        return hits

    @staticmethod
    def _hit(item: object, score: float, max_words: int) -> Hit | None:
        """The hit of one search result, or None when the result is skipped.

        Only ``title`` and ``snippet`` are read; every other field is ignored.
        """
        if not isinstance(item, dict):
            return None
        raw_title = item.get("title")
        url = _page_url(raw_title)
        if url is None:
            return None
        page = Page(
            url,
            host_of(url),
            title=clean_text(raw_title),
            snippet=cut_words(clean_text(item.get("snippet")), max_words),
            source=_NAME,
            capture_ts=None,
            dateline=None,
            date_basis="unknown",
            replay_url=None,
            digest=None,
        )
        return Hit(
            page=page,
            lane=_NAME,
            score=score,
            evidence_date=None,
            evidence_basis=None,
            evidence_count=0,
            extra={},
        )
