"""The NASA ADS lane: astronomy and physics literature from the NASA Astrophysics Data System.

A bring-your-own-key lane (design/TRACKD_CONTRACT.md section 6.12). It stays
off until the operator sets their own API token in the environment variable
``PASTSEARCH_ADS_TOKEN``; nothing here creates a token or an account. The
token is read at the moment of use and sent only in the ``Authorization``
header, to ``api.adsabs.harvard.edu``, over HTTPS, and never followed through
a redirect.

One search is one GET of ``QUERY_URL`` through ``app.net`` (kind ``other``,
``follow_redirects=False``), paced at ``cfg.nasa_ads_per_second`` (one request
per 2 seconds by default) and counted against the daily ``nasa_ads`` counter
(200 a day by default). Nothing is retried.

Local mode only, and nothing is cached (``CACHE_TTL_S = 0.0``): the ADS API
terms bar redistributing the data to third parties and making copies of it.
The lane stores nothing anywhere; after the merge ``search_past`` also keeps
these addresses out of the answers log (``remote_common.NO_ANSWER_LOG``).

Every hit is a pointer to the ADS abstract page of a record, with its title
and the publication date ADS records for it in ``extra["item_date"]`` (kind
``published``). It is not a capture of a web page: no capture time, no
dateline, no evidence date, so its period label is U and it is never period
evidence. No author field is ever copied.

Documentation read for this module, on 2026-12-17:

* https://github.com/adsabs/adsabs-dev-api/blob/master/README.md (the
  introductory API documentation linked from https://ui.adsabs.harvard.edu/help/api/):
  "All API requests must pass your token in an ``Authorization: Bearer
  <token>`` HTTP header", and the example address
  ``https://api.adsabs.harvard.edu/v1/search/query?q=star``. It also says each
  endpoint has its own daily limit, reported in ``X-RateLimit-*`` headers.
* https://github.com/adsabs/adsabs-dev-api/blob/master/API_documentation_UNIXshell/Search_API.ipynb
  (read as its raw file): the base address ``https://api.adsabs.harvard.edu/v1/search``
  with ``/query``; ``q`` (required, at most 1000 characters), ``rows``
  (default 10, at most 2000), ``start`` (default 0) and ``fl`` (comma-separated
  field names); example answers with ``response`` holding ``docs``; ``title``
  shown as a list; ``bibcode`` a single string; ``pubdate`` described as
  ``YYYY-MM-DD`` whose day is always ``00``.

Still unconfirmed ([U]): whether ``doi`` is a list (coded as the contract says,
the first item of a list); the abstract page address form ``ABSTRACT_PAGE``;
the ``year:Y1-Y2`` clause (the contract reads it as inclusive; the notebook
shows the forms ``year:[2012 TO 2013]`` and ``pubdate:[2005-01 TO 2007-01]``).

This module must never send more than one request per search, never keep the
token, never put the token, the query, an address or an exception's text into
a reason, a note, a hit or a cache key, and never log.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import TYPE_CHECKING, Any

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    Window,
    check_search_args,
    result_from_exception,
)
from pastsearch.lanes.remote_common import (
    BUSY_HOLD_S,
    REASON_BUSY,
    REASON_FIRST_CALL,
    REASON_KEY_REFUSED,
    cache_for,
    clean_text,
    env_secret,
    first_call_done,
    hold_result,
    item_extra,
    overlaps,
    read_json,
    reason_http,
    reason_no_key,
    reason_unreadable,
    request_key,
    source_date,
    window_years,
)
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "ABSTRACT_PAGE",
    "CACHE_TTL_S",
    "FIELDS",
    "HOST",
    "KEY_ENV",
    "KEY_SENT_AS",
    "NOTES",
    "PAGE_MAX",
    "QUERY_URL",
    "SERVICE",
    "NasaAdsLane",
]

QUERY_URL = "https://api.adsabs.harvard.edu/v1/search/query"
HOST = "api.adsabs.harvard.edu"
SERVICE = "NASA ADS"
KEY_ENV = "PASTSEARCH_ADS_TOKEN"
# The most records asked for in one request (the API allows up to 2000 rows).
PAGE_MAX = 50
# Nothing is cached: the API terms bar keeping copies of the data.
CACHE_TTL_S = 0.0
KEY_SENT_AS = "the Authorization header"
FIELDS = "bibcode,title,pubdate,doi"
ABSTRACT_PAGE = "https://ui.adsabs.harvard.edu/abs/{bibcode}/abstract"
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "NASA ADS: dates are publication dates from its records; no archived copy is involved",
    ),
    (
        "licence",
        "NASA ADS results are for the operator only: its API terms bar redistributing "
        "the data or keeping copies",
    ),
]

_ITEM_DATE_KIND = "published"
_MAX_BIBCODE_CHARS = 40
_DOI_RE = re.compile(r"10\.[0-9]{4,9}/\S+")


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: ``q``, ``fl``, ``rows``, ``start``.

    ``q`` is the query text, plus `` year:Y1-Y2`` (the window's years) only
    when both bounds exist; with one side open the service gets no date
    clause and the lane filters. ``rows`` is ``min(count, PAGE_MAX)``. The
    token is never a parameter.
    """
    low, high = window_years(window)
    q = text if low is None or high is None else f"{text} year:{low}-{high}"
    return [("q", q), ("fl", FIELDS), ("rows", str(min(count, PAGE_MAX))), ("start", "0")]


def _bibcode(value: object) -> str | None:
    """The bibcode stripped, when it is text of 1 to 40 printable characters; else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not 1 <= len(text) <= _MAX_BIBCODE_CHARS or not text.isprintable():
        return None
    return text


def _title(value: object) -> str | None:
    """``clean_text`` of the first item of the ``title`` list; None for anything else."""
    if not isinstance(value, list) or not value:
        return None
    return clean_text(value[0])


def _doi(value: object) -> str | None:
    """The first item of the ``doi`` list when it is a bare DOI (``10.NNNN/...``); else None."""
    if not isinstance(value, list) or not value or not isinstance(value[0], str):
        return None
    text = value[0].strip()
    return text if _DOI_RE.fullmatch(text) else None


def _hit(doc: object, window: Window, score: float) -> Hit | None:
    """The hit of one record of the answer, or None when the record is dropped.

    Dropped: a record that is not an object, has no usable bibcode, or whose
    publication date does not overlap the window (an undated record is kept
    only when the window is open on both sides).
    """
    if not isinstance(doc, dict):
        return None
    bibcode = _bibcode(doc.get("bibcode"))
    if bibcode is None:
        return None
    date_text = source_date(doc.get("pubdate"))
    if not overlaps(window, date_text):
        return None
    url = ABSTRACT_PAGE.format(bibcode=urllib.parse.quote(bibcode, safe=""))
    page = Page(
        url,
        host_of(url),
        title=_title(doc.get("title")),
        snippet=None,
        source="nasa_ads",
        capture_ts=None,
        dateline=None,
        date_basis="unknown",
        replay_url=None,
        digest=None,
    )
    extra: dict[str, Any] = {}
    doi = _doi(doc.get("doi"))
    if doi is not None:
        extra["doi"] = doi
    extra.update(item_extra(date_text, _ITEM_DATE_KIND))
    return Hit(
        page=page,
        lane="nasa_ads",
        score=score,
        evidence_date=None,
        evidence_basis=None,
        evidence_count=0,
        extra=extra,
    )


class NasaAdsLane:
    """The ``nasa_ads`` search lane (source id ``nasa_ads``; remote; the operator's own token).

    Built with the app (``NasaAdsLane(app)``); the constructor only keeps it
    and never reads the token.
    """

    name = "nasa_ads"
    source_id = "nasa_ads"
    remote = True
    service = SERVICE
    host = HOST
    key_sent_as = KEY_SENT_AS

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may run now, checked in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_nasa_ads`` is off;
        ``(False, reason_no_key(KEY_ENV))`` when no token is set in the
        environment; ``(False, REASON_FIRST_CALL)`` until the operator's first
        live call (``pastsearch lane-check``) has been recorded; else
        ``(True, "")``. Sends nothing; the token is read, never kept.
        """
        if not getattr(app.cfg, "enable_nasa_ads", False):
            return False, REASON_DISABLED
        if env_secret(KEY_ENV) is None:
            return False, reason_no_key(KEY_ENV)
        if not first_call_done(app, self.name):
            return False, REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """NASA ADS records that match ``query`` in the window, in the order ADS ranks them.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then. When
        ``available`` refuses, ``not_enabled`` with its reason and no request.

        Otherwise exactly one request: ``GET QUERY_URL`` with the parameters
        ``q, fl, rows, start`` in that order (``q`` the text, plus
        `` year:Y1-Y2`` when the window has both bounds; ``fl`` ``FIELDS``;
        ``rows`` ``min(limit, PAGE_MAX)``; ``start`` ``0``), the header
        ``Authorization: Bearer <token>``, kind ``other``, no redirect
        followed. Nothing is cached (``CACHE_TTL_S`` is 0): two identical
        searches send two requests.

        Each record of ``response.docs`` with a bibcode of 1 to 40 printable
        characters becomes a hit on ``ABSTRACT_PAGE`` (the bibcode
        percent-encoded), titled ``clean_text(title[0])``, with no snippet,
        ``extra["doi"]`` when the first item of ``doi`` is a bare DOI, and
        ``extra["item_date"]``/``extra["item_date_kind"] = "published"`` from
        ``source_date(pubdate)``. Every record is re-checked against the
        window with ``remote_common.overlaps``. ``score`` is ``(n - i) / n``;
        hits are de-duplicated by ``util.url_key`` (first wins), at most
        ``limit``, in the answer's order.

        A ``PastsearchError`` from ``app.net`` becomes
        ``result_from_exception``. 401 and 403 give ``error`` with
        ``REASON_KEY_REFUSED``; 503 holds the host for ``BUSY_HOLD_S`` and
        gives ``upstream_cooldown`` with ``REASON_BUSY``; any other status
        than 200 (every 3xx included) gives ``error`` with
        ``reason_http(SERVICE, code)``; an answer of the wrong shape gives
        ``error`` with ``reason_unreadable(SERVICE)``. Never raises for the
        answer, and the token is in no result.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        days = window.to_dict()
        pair = (days["from"], days["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count)
        key = request_key(self.name, QUERY_URL, params, pair, count)
        cache = cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        token = env_secret(KEY_ENV)
        if token is None:
            return LaneResult([], "not_enabled", reason_no_key(KEY_ENV), window=pair)
        try:
            response = app.net.get(
                QUERY_URL,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                kind="other",
                follow_redirects=False,
            )
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status in (401, 403):
            return LaneResult([], "error", REASON_KEY_REFUSED)
        if status == 503:
            return hold_result(app, HOST, BUSY_HOLD_S, REASON_BUSY)
        if status != 200:
            return LaneResult([], "error", reason_http(SERVICE, status))
        data = read_json(response)
        body = data.get("response") if isinstance(data, dict) else None
        docs = body.get("docs") if isinstance(body, dict) else None
        if not isinstance(docs, list):
            return LaneResult([], "error", reason_unreadable(SERVICE))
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
