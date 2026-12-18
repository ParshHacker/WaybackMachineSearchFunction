"""The Chronicling America lane: digitised US newspaper pages, searched through the loc.gov API.

One search is at most one GET of ``SEARCH_URL`` (the Library of Congress's
Chronicling America collection, ``dl=page``) through ``app.net``, kind
``other``, never following a redirect. The request shares the ``loc`` pace,
daily counter and holds with the ``loc`` lane: the Library asks automated
programs for at most 10 requests a minute in total.

Each hit points at the Library's own record of one newspaper page. Its title
is the record's title, its snippet one quote of at most ``quote_max_words``
words from the page's OCR text, around the first word that matches the
question. The date in the record travels as ``extra["item_date"]`` with
``extra["item_date_kind"] == "dated"``: the documentation read does not say
which date the ``date`` field holds, so the lane never calls it an issue date,
and it is never an evidence date (Track D contract 5.4). A hit has no capture
time and no dateline; its period label is U.

The lane needs a window with both a start and an end: the API refuses a
search with more than 100,000 results, and an open-ended newspaper search
would often be one. Without both bounds it sends nothing and reports
``not_enabled`` with ``REASON_NO_WINDOW``.

Documentation (Track D contract section 6.3):
https://www.loc.gov/apis/additional-apis/chronicling-america-api/ and the
Library's data-exploration README for Chronicling America. These pages were
not read by this module's engineer: the assignment forbade any call to an
outside service, so this module is coded to the contract as written. The
items the contract marks ``[U]`` stay open until the operator's first live
call (``pastsearch lane-check``): ``c`` as the page-size parameter of this
endpoint, the ``results`` list, the ``url``, ``title`` and ``full_text``
fields, and which date the ``date`` field holds. Read by the research on
2026-12-16 ([R]): ``dl``, ``qs``, ``ops``, ``start_date`` and ``end_date``
(YYYY-MM-DD), a field named ``date``, and the 100,000-result refusal.

Status handling is the loc lane's, written out here: a 403, or an HTML page
where JSON was expected (a CAPTCHA page), holds loc.gov for an hour; a fresh
429 holds it for an hour too (the Library blocks an over-limit client for one
hour, longer than ``Net``'s own hold); a 503 holds it for 900 seconds; any
other 4xx is an error with ``QUERY_NOTE``. Nothing ever retries, and nothing
tries to get past a block or a CAPTCHA.

This module never sends more than one request per search, never copies a
person field (``contributor`` and the like) into a hit, never keeps more of
the OCR text than one quote, and never puts an exception's text, an address,
a key or the question into a reason or a note.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    Window,
    check_search_args,
    result_from_exception,
)
from pastsearch.lanes.remote_common import (
    BLOCK_HOLD_S,
    BUSY_HOLD_S,
    CACHE_TTL_S as _COMMON_CACHE_TTL_S,
)
from pastsearch.lanes.remote_common import (
    REASON_BLOCKED,
    REASON_BUSY,
    REASON_FIRST_CALL,
    REASON_NO_WINDOW,
    cache_for,
    clean_text,
    first_call_done,
    hold_result,
    is_html,
    item_extra,
    overlaps,
    query_tokens,
    quote_around,
    read_json,
    reason_http,
    reason_unreadable,
    request_key,
    source_date,
    url_on,
    window_days,
)
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError, RateLimited
from pastsearch.util import DateLike, host_of, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "CACHE_TTL_S",
    "HOST",
    "ITEM_DATE_KIND",
    "NOTES",
    "PAGE_MAX",
    "QUERY_NOTE",
    "SEARCH_URL",
    "SERVICE",
    "ChroniclingAmericaLane",
]

SEARCH_URL = "https://www.loc.gov/collections/chronicling-america/"
HOST = "loc.gov"
SERVICE = "Chronicling America"
PAGE_MAX = 20
CACHE_TTL_S = _COMMON_CACHE_TTL_S
# What kind of date the record's ``date`` field is (remote_common.ITEM_DATE_KINDS).
ITEM_DATE_KIND = "dated"
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Chronicling America: dates come from the date field of each page record, expected to be "
        "the newspaper's issue date but not defined in the documentation read; the text is OCR of "
        "a scanned page, not an archived web copy",
    )
]
QUERY_NOTE: tuple[str, str] = (
    "query",
    "Chronicling America refuses searches with more than 100,000 results; "
    "a narrower window or more words may help",
)


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]]:
    """The request's parameters, in this order: fo, dl, qs, ops, start_date, end_date, c.

    ``start_date`` and ``end_date`` are the window's days (YYYY-MM-DD); the
    caller has already checked that both exist. ``c`` is ``min(count, PAGE_MAX)``.
    """
    start, end = window_days(window)
    if start is None or end is None:
        raise ValueError("Chronicling America needs a window with a start and an end")
    return [
        ("fo", "json"),
        ("dl", "page"),
        ("qs", text),
        ("ops", "AND"),
        ("start_date", start),
        ("end_date", end),
        ("c", str(min(count, PAGE_MAX))),
    ]


def _results(data: object) -> list[Any] | None:
    """The answer's ``results`` list, or None when the answer is not of the documented shape.

    The answer must be a JSON object whose ``results`` is a list. A non-empty
    list none of whose entries is an object is not the documented shape
    either; a list that mixes objects with other values is usable, and the
    other values are skipped one by one.
    """
    if not isinstance(data, dict):
        return None
    results = data.get("results")
    if not isinstance(results, list):
        return None
    if results and not any(isinstance(entry, dict) for entry in results):
        return None
    return results


class ChroniclingAmericaLane:
    """The ``chronicling_america`` search lane (source id ``chronicling_america``; remote).

    Built with the app (``ChroniclingAmericaLane(app)``); the constructor only
    keeps it. Key-free and on by default, but silent until the operator's
    first live call has been recorded (``pastsearch lane-check``).
    """

    name = "chronicling_america"
    source_id = "chronicling_america"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may send now: ``(True, "")`` or ``(False, reason)``.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_chronicling_america``
        is off (a missing setting counts as off), else ``(False,
        REASON_FIRST_CALL)`` until the operator's first live call is recorded,
        else ``(True, "")``. Licence and mode are ``lanes.build``'s business.
        Sends and writes nothing.
        """
        if not getattr(app.cfg, "enable_chronicling_america", False):
            return False, REASON_DISABLED
        if not first_call_done(app, self.name):
            return False, REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Newspaper pages that match ``query`` in the window, in the order the service ranks them.

        ``ValueError`` (nothing sent) for a query that is empty after strip or
        over 500 characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``). When the lane is not available, the
        result is ``not_enabled`` with the reason of ``available``; when the
        window lacks a start or an end, ``not_enabled`` with
        ``REASON_NO_WINDOW`` and no notes. Neither sends anything.

        Otherwise at most one request: ``GET SEARCH_URL`` with ``fo=json,
        dl=page, qs=<query>, ops=AND, start_date, end_date, c=min(limit,
        PAGE_MAX)`` in that order, no redirect followed, unless the app's lane
        cache already holds the answer for this question, window and limit
        (24 hours; a cache hit sends nothing).

        Each object of ``results`` with an address on loc.gov (``url``) and,
        within the window, a readable ``date`` becomes a hit:
        ``Page(url, host_of(url), title=clean_text(title), snippet=<a quote of
        at most quote_max_words words of full_text around the first matching
        word, or None>, source="chronicling_america", date_basis="unknown")``
        with ``score = (n - i) / n`` and ``extra = item_extra(date, "dated")``.
        Hits keep the answer's order, are de-duplicated by ``url_key`` (the
        first wins) and are at most ``limit``. A ``searched`` result carries
        ``NOTES`` and is cached.

        Refusals become results, never exceptions: a fresh 429 (``RateLimited``
        when no hold was in force just before), a 403 or an HTML answer give
        ``upstream_cooldown`` with ``REASON_BLOCKED`` and an hour's hold on
        loc.gov; a 503 gives ``upstream_cooldown`` with ``REASON_BUSY`` and a
        900-second hold; any other ``PastsearchError`` (a hold already in
        force, offline, the daily ``loc`` counter, a time-out, a failed
        connection) becomes ``result_from_exception``. A 4xx other than 403
        and 429 gives ``error`` with ``reason_http`` and ``[QUERY_NOTE]``; any
        other status, every 3xx included, ``error`` with ``reason_http``; an
        answer that is not the documented JSON, ``error`` with
        ``reason_unreadable``.
        """
        app = self._app
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        if window.start is None or window.end is None:
            return LaneResult([], "not_enabled", REASON_NO_WINDOW, window=pair)
        params = _params(text, window, count)
        key = request_key(self.name, SEARCH_URL, params, pair, count)
        cache = cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        held_before = app.net.held_for(SEARCH_URL, "other") > 0
        try:
            response = app.net.get(SEARCH_URL, params=params, kind="other", follow_redirects=False)
        except RateLimited as exc:
            if held_before:
                return result_from_exception(exc)
            return hold_result(app, HOST, BLOCK_HOLD_S, REASON_BLOCKED)
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 403 or (status == 200 and is_html(response)):
            return hold_result(app, HOST, BLOCK_HOLD_S, REASON_BLOCKED)
        if status == 503:
            return hold_result(app, HOST, BUSY_HOLD_S, REASON_BUSY)
        if 400 <= status < 500 and status != 429:
            return LaneResult([], "error", reason_http(SERVICE, status), notes=[QUERY_NOTE])
        if status != 200:
            return LaneResult([], "error", reason_http(SERVICE, status))
        results = _results(read_json(response))
        if results is None:
            return LaneResult([], "error", reason_unreadable(SERVICE))
        tokens = query_tokens(text)
        quote_max = app.cfg.quote_max_words
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(results)
        for position, entry in enumerate(results):
            if len(hits) == count:
                break
            hit = _hit(entry, window, (total - position) / total, tokens, quote_max)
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


def _hit(
    entry: object, window: Window, score: float, tokens: list[str], quote_max: int
) -> Hit | None:
    """The hit of one page record, or None when the record is dropped.

    Dropped: a record that is not an object, one without an address on
    loc.gov, and one whose ``date`` is unreadable while the window has a
    bound, or does not overlap the window. Only ``url``, ``title``, ``date``
    and ``full_text`` are read; no other field is copied.
    """
    if not isinstance(entry, dict):
        return None
    url = url_on(entry.get("url"), HOST)
    if url is None or not url_key(url):
        return None
    date_text = source_date(entry.get("date"))
    if not overlaps(window, date_text):
        return None
    full_text = entry.get("full_text")
    snippet = quote_around(full_text, tokens, quote_max) if isinstance(full_text, str) else None
    page = Page(
        url,
        host_of(url),
        title=clean_text(entry.get("title")),
        snippet=snippet,
        source="chronicling_america",
        capture_ts=None,
        dateline=None,
        date_basis="unknown",
        replay_url=None,
        digest=None,
    )
    return Hit(
        page=page,
        lane="chronicling_america",
        score=score,
        evidence_date=None,
        evidence_basis=None,
        evidence_count=0,
        extra=item_extra(date_text, ITEM_DATE_KIND),
    )
