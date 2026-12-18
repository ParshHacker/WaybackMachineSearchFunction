"""The Wellcome Collection lane: the catalogue's works, searched by words and production date.

Wellcome Collection is a museum and library of medicine and health history.
Its Catalogue API needs no sign-up. One search is one GET of ``WORKS_URL``
through ``app.net`` (kind ``other``, redirects not followed), paced at
``cfg.wellcome_per_second`` (1 a second by default; the service publishes no
figure, so this is a cautious choice) and counted against the daily
``wellcome`` counter (300 a day by default).

Documentation read on 2026-12-17:

* https://developers.wellcomecollection.org/docs/catalogue: no sign up or
  authentication; data Wellcome created is CC0, other data is not covered by
  that; a full harvest should use the daily snapshot, not the API; no rate
  limit is stated.
* https://developers.wellcomecollection.org/api/catalogue: the works address
  ``https://api.wellcomecollection.org/catalogue/v2/works``; ``query`` is the
  full-text search; ``production.dates.from`` and ``production.dates.to`` are
  ``YYYY-MM-DD`` and inclusive ("on or after", "on or before"); ``pageSize``
  is 1 to 100; unrecognised query parameters are ignored rather than
  rejected; the answer's list is ``results``, and a work has ``id``,
  ``title``, ``contributors`` and ``production``, each production entry
  ``dates`` whose items have a ``label`` and a ``type``.

Still unconfirmed: the form of a work's public page (``WORK_PAGE`` + id) and
the form of a work id (the reference does not give one; the lane accepts 1 to
32 letters and digits).

Because the service silently ignores a parameter it does not know, a mistyped
or renamed date filter would return works from any time without an error.
The lane therefore re-checks every work's own date against the window, and a
work with no readable date is dropped whenever the window has a bound.

A hit is a pointer to the catalogue's own page for a work, with the work's
title and the production date the catalogue records for it, in
``extra["item_date"]`` with ``extra["item_date_kind"] == "produced"``. It is
not a capture of a web page: it has no capture time, no dateline and no
evidence date, and its period label is always U. The lane never copies
``contributors`` or any other field of the answer beyond the id, the title
and the production date.

This module never sends more than one request per search, never retries,
never requests an address found in an answer, never logs, and never puts an
exception's text, an address or the query into a reason or a note.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import httpx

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
    "ITEM_DATE_KIND",
    "NOTES",
    "PAGE_MAX",
    "SERVICE",
    "WORKS_URL",
    "WORK_PAGE",
    "WellcomeLane",
]

WORKS_URL = "https://api.wellcomecollection.org/catalogue/v2/works"
HOST = "api.wellcomecollection.org"
SERVICE = "Wellcome Collection"
# At most this many works per request (the API allows 1 to 100).
PAGE_MAX = 50
# The catalogue's public page of a work: WORK_PAGE + id (unconfirmed form).
WORK_PAGE = "https://wellcomecollection.org/works/"
CACHE_TTL_S = rc.CACHE_TTL_S
# What kind of date a hit's item date is (remote_common.ITEM_DATE_KINDS).
ITEM_DATE_KIND = "produced"
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Wellcome Collection: dates are production dates from its catalogue; "
        "no archived copy is involved",
    )
]

_ID_RE = re.compile(r"[A-Za-z0-9]{1,32}")


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]]:
    """The request's parameters in order: query, production.dates.from, production.dates.to, pageSize.

    The two dates are the window's days (``Window.to_dict``), each left out
    for an open side; ``pageSize`` is ``min(count, PAGE_MAX)``.
    """
    days = window.to_dict()
    pairs: list[tuple[str, str | None]] = [
        ("query", text),
        ("production.dates.from", days["from"]),
        ("production.dates.to", days["to"]),
        ("pageSize", str(min(count, PAGE_MAX))),
    ]
    return [(name, value) for name, value in pairs if value is not None]


def _work_url(value: object) -> str | None:
    """``WORK_PAGE + id`` when ``id`` is text of 1 to 32 letters and digits, else None."""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        return None
    return WORK_PAGE + value


def _production_date(production: object) -> str | None:
    """The first ``label`` in ``production[*].dates[*]`` that gives a date, at its own precision.

    Each label is read with ``source_date``, else ``first_year``. Entries of
    the wrong type are skipped; None when no label gives a date.
    """
    if not isinstance(production, list):
        return None
    for entry in production:
        dates = entry.get("dates") if isinstance(entry, dict) else None
        if not isinstance(dates, list):
            continue
        for item in dates:
            label = item.get("label") if isinstance(item, dict) else None
            if not isinstance(label, str):
                continue
            found = rc.source_date(label) or rc.first_year(label)
            if found is not None:
                return found
    return None


class WellcomeLane:
    """The ``wellcome`` search lane (source id ``wellcome``; remote, key-free, on by default).

    Built with the app (``WellcomeLane(app)``); the constructor only keeps it.
    """

    name = "wellcome"
    source_id = "wellcome"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may send now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_wellcome`` is false (or
        the configuration has no such field yet); ``(False,
        REASON_FIRST_CALL)`` until the operator has made the first live call
        (``pastsearch lane-check``); else ``(True, "")``. Sends nothing.
        """
        if not getattr(app.cfg, "enable_wellcome", False):
            return False, REASON_DISABLED
        if not rc.first_call_done(app, self.name):
            return False, rc.REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """The catalogue's works that match ``query`` and were produced in the window.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        When the lane is not available: ``not_enabled`` with the reason of
        ``available``, no request. When the same request, window and limit
        were answered within ``CACHE_TTL_S`` by this App: a copy of that
        result, no request. Otherwise exactly one request, ``GET WORKS_URL``
        with ``query``, ``production.dates.from``, ``production.dates.to``
        and ``pageSize`` in that order (an open side left out, ``pageSize``
        ``min(limit, PAGE_MAX)``), redirects not followed.

        Each work of ``results``, in the answer's order, becomes
        ``Hit(page=Page(WORK_PAGE + id, ..., title=clean_text(title),
        snippet=None, source="wellcome", capture_ts=None, dateline=None,
        date_basis="unknown", replay_url=None, digest=None),
        lane="wellcome", score=(n - i) / n, extra=item_extra(date,
        "produced"))``, ``i`` its place among the ``n`` works and ``date`` the
        first production date label read by ``source_date`` or
        ``first_year``. A work is dropped when its ``id`` is not 1 to 32
        letters and digits, when its date does not overlap the window, or
        when it has no readable date and the window has a bound. Hits are
        de-duplicated by ``url_key`` (the first wins), at most ``limit``. The
        result is ``searched`` with ``window`` the window's pair of days and
        ``notes == NOTES``, and is cached.

        A ``PastsearchError`` from ``app.net`` (offline, a hold, a 429, the
        daily cap, a time-out, a failed connection) gives
        ``result_from_exception``. HTTP 403 holds ``HOST`` for an hour
        (``upstream_cooldown``, ``REASON_BLOCKED``); HTTP 503 holds it for
        900 s (``REASON_BUSY``); any other status, a 3xx included, gives
        ``error`` with ``reason_http(SERVICE, code)``; a 200 whose body is not
        a JSON object with a ``results`` list gives ``error`` with
        ``reason_unreadable(SERVICE)``. Only ``searched`` results are cached.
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
        key = rc.request_key(self.name, WORKS_URL, params, pair, count)
        cache = rc.cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            response = app.net.get(WORKS_URL, params=params, kind="other", follow_redirects=False)
        except PastsearchError as exc:
            return result_from_exception(exc)
        failed = self._status_result(response)
        if failed is not None:
            return failed
        data = rc.read_json(response)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return LaneResult([], "error", rc.reason_unreadable(SERVICE))
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(results)
        for position, work in enumerate(results):
            if len(hits) == count:
                break
            hit = self._hit(work, window, (total - position) / total)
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

    def _status_result(self, response: httpx.Response) -> LaneResult | None:
        """None for HTTP 200; else the result for the status (a hold for 403 and 503)."""
        code = response.status_code
        if code == 200:
            return None
        if code == 403:
            return rc.hold_result(self._app, HOST, rc.BLOCK_HOLD_S, rc.REASON_BLOCKED)
        if code == 503:
            return rc.hold_result(self._app, HOST, rc.BUSY_HOLD_S, rc.REASON_BUSY)
        return LaneResult([], "error", rc.reason_http(SERVICE, code))

    @staticmethod
    def _hit(work: object, window: Window, score: float) -> Hit | None:
        """The hit of one work of the answer, or None when the work is dropped."""
        if not isinstance(work, dict):
            return None
        url = _work_url(work.get("id"))
        if url is None:
            return None
        item_date = _production_date(work.get("production"))
        if not rc.overlaps(window, item_date):
            return None
        page = Page(
            url,
            host_of(url),
            title=rc.clean_text(work.get("title")),
            snippet=None,
            source="wellcome",
            capture_ts=None,
            dateline=None,
            date_basis="unknown",
            replay_url=None,
            digest=None,
        )
        extra: dict[str, Any] = dict(rc.item_extra(item_date, ITEM_DATE_KIND))
        return Hit(page=page, lane="wellcome", score=score, extra=extra)
