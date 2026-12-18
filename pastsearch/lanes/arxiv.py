"""The arXiv lane: preprints first submitted in the window, pointed at by their abstract pages.

Documentation read on 2026-12-17: https://info.arxiv.org/help/api/user-manual.html
(the query parameters, the ``all:`` prefix, the ``AND`` operator, the
``submittedDate:[YYYYMMDDTTTT TO YYYYMMDDTTTT]`` filter "to the minute, in
GMT", the Atom entry elements ``id``, ``published``, ``title``, ``summary``,
``link`` with ``rel="alternate"`` for the abstract page and ``arxiv:doi``, and
"a 3 second delay" between calls). The page says ``published`` holds the date
on which version 1 of the article was submitted, and that one call a day per
query is enough. Its base address is written ``http://export.arxiv.org/api/query``;
this lane sends HTTPS to the same host and path, as design/TRACKD_CONTRACT.md
section 6.5 pins. Terms of use: https://info.arxiv.org/help/api/tou.html (not
re-read here; their points are recorded in the source manifest entry).

One search is at most one GET of ``QUERY_URL`` through ``app.net`` (kind
``other``, ``follow_redirects=False``), sent while this module's
``_REQUEST_LOCK`` is held, because arXiv asks for one connection. ``Net``
paces the host at ``cfg.arxiv_per_second`` (one request every 4 seconds by
default, never faster than one every 3), spends the daily ``arxiv`` counter
(300 by default) and holds the host after a 429. Answers are kept in memory
for ``CACHE_TTL_S`` (``remote_common.cache_for``), never on disk, because a
request holds the question's words.

A hit is a pointer to an abstract page on arxiv.org, with the title, a short
quote of the abstract and, in ``extra["item_date"]`` (kind ``submitted``),
the time the first version was submitted. It is not a capture of a web page:
no capture time, no dateline, no evidence date, so its period label is U and
it never counts as period evidence.

This module must never send more than one request per search, never follow a
redirect, never fetch a PDF or an abstract page, never present pastsearch as
endorsed by arXiv, never copy an author or any other field of the answer
beyond those listed in ``ArxivLane.search``, never retry, never log, never
let a ``PastsearchError`` out, and never put the text of an exception, a URL
or the query into a reason or a note.
"""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime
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
    REASON_BLOCKED,
    REASON_BUSY,
    REASON_FIRST_CALL,
    cache_for,
    clean_text,
    cut_words,
    first_call_done,
    hold_result,
    item_extra,
    local_name,
    overlaps,
    parse_xml,
    query_tokens,
    reason_http,
    reason_unreadable,
    request_key,
    url_on,
)
from pastsearch.lanes.remote_common import CACHE_TTL_S as _COMMON_TTL_S
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, parse_date, to_iso, url_key

if TYPE_CHECKING:
    from lxml import etree

    from pastsearch.app import App

__all__ = [
    "CACHE_TTL_S",
    "FIRST_MINUTE",
    "HOST",
    "MAX_TOKENS",
    "NOTES",
    "PAGE_MAX",
    "QUERY_URL",
    "SERVICE",
    "ArxivLane",
]

QUERY_URL = "https://export.arxiv.org/api/query"
HOST = "export.arxiv.org"
SERVICE = "arXiv"
# The most entries one request asks for (the API allows slices of up to 2,000).
PAGE_MAX = 50
# The most query words sent, each as one ``all:`` term.
MAX_TOKENS = 8
# The lower bound of a window open at its start: arXiv holds preprints from 1991 on.
FIRST_MINUTE = "199101010000"
NOTES: list[tuple[str, str]] = [
    ("dates", "arXiv: dates are when the e-print was first submitted; no archived copy is involved")
]
# Seconds an answer stays in the in-memory cache.
CACHE_TTL_S: float = _COMMON_TTL_S

# arXiv asks for one connection: every request of this lane is sent under this lock.
_REQUEST_LOCK = threading.Lock()

# The host every abstract-page address must be on (or a subdomain of).
_PAGE_HOST = "arxiv.org"
_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_HTTP_RE = re.compile(r"^http://", re.IGNORECASE)


def _minute(value: datetime) -> str:
    """``value`` (UTC) as arXiv's ``YYYYMMDDHHMM``."""
    return value.astimezone(UTC).strftime("%Y%m%d%H%M")


def _search_query(text: str, window: Window, wall_now: float) -> str | None:
    """The ``search_query`` value, or None when the text has no usable words.

    ``" AND ".join(f"all:{t}" ...)`` over ``query_tokens(text, MAX_TOKENS)``;
    when the window has a bound, ``" AND submittedDate:[lo TO hi]"`` follows,
    ``lo`` the start as ``%Y%m%d%H%M`` (open: ``FIRST_MINUTE``) and ``hi`` the
    end as ``%Y%m%d%H%M`` (open: the UTC day of ``wall_now`` followed by
    ``2359``, so the request stays the same all day and the cache can answer).
    """
    tokens = query_tokens(text, MAX_TOKENS)
    if not tokens:
        return None
    query = " AND ".join(f"all:{token}" for token in tokens)
    if window.is_open:
        return query
    low = FIRST_MINUTE if window.start is None else _minute(window.start)
    if window.end is None:
        high = datetime.fromtimestamp(wall_now, UTC).strftime("%Y%m%d") + "2359"
    else:
        high = _minute(window.end)
    return f"{query} AND submittedDate:[{low} TO {high}]"


def _params(text: str, window: Window, count: int, wall_now: float) -> list[tuple[str, str]] | None:
    """The request's parameters in order, or None when the text has no usable words.

    ``search_query, start, max_results, sortBy, sortOrder``; ``start`` is
    ``"0"``, ``max_results`` is ``min(count, PAGE_MAX)``, the sort is
    ``relevance``, ``descending``.
    """
    query = _search_query(text, window, wall_now)
    if query is None:
        return None
    return [
        ("search_query", query),
        ("start", "0"),
        ("max_results", str(min(count, PAGE_MAX))),
        ("sortBy", "relevance"),
        ("sortOrder", "descending"),
    ]


def _children(entry: etree._Element, name: str) -> list[etree._Element]:
    """The direct child elements of ``entry`` whose local name is ``name``, in order."""
    return [child for child in entry if isinstance(child.tag, str) and local_name(child) == name]


def _text_of(element: etree._Element | None) -> str | None:
    """All the text inside ``element``, or None when there is no element."""
    if element is None:
        return None
    return "".join(element.itertext())


def _first_text(entry: etree._Element, name: str) -> str | None:
    """The text of the first child named ``name``, or None."""
    found = _children(entry, name)
    return _text_of(found[0]) if found else None


def _page_url(entry: etree._Element) -> str | None:
    """The abstract-page address of an entry, as https, or None when it has none on arxiv.org.

    The ``href`` of the first ``link`` whose ``rel`` is ``alternate``, else
    the text of ``id``; either is used only when ``url_on(..., "arxiv.org")``
    accepts it. ``http://`` becomes ``https://``.
    """
    candidates: list[object] = [
        link.get("href") for link in _children(entry, "link") if link.get("rel") == "alternate"
    ][:1]
    candidates.append(_first_text(entry, "id"))
    for candidate in candidates:
        url = url_on(candidate, _PAGE_HOST)
        if url is not None:
            return _HTTP_RE.sub("https://", url, count=1)
    return None


def _submitted(entry: etree._Element) -> str | None:
    """``to_iso`` of the entry's ``published`` time (the first version's submission), or None."""
    text = _first_text(entry, "published")
    if text is None or not text.strip():
        return None
    when = parse_date(text.strip())
    return None if when is None else to_iso(when)


def _doi(entry: etree._Element) -> str | None:
    """The text of the first element named ``doi`` when it is a bare DOI, else None."""
    text = _first_text(entry, "doi")
    if text is None:
        return None
    text = text.strip()
    return text if _DOI_RE.match(text) else None


class ArxivLane:
    """The ``arxiv`` search lane (source id ``arxiv``; remote, key-free, one connection).

    Built with the app (``ArxivLane(app)``); the constructor only keeps it.
    """

    name = "arxiv"
    source_id = "arxiv"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may run now.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_arxiv`` is off (or not
        set); ``(False, REASON_FIRST_CALL)`` until the operator's first live
        call through ``pastsearch lane-check`` is recorded; else ``(True, "")``.
        """
        if not getattr(app.cfg, "enable_arxiv", False):
            return False, REASON_DISABLED
        if not first_call_done(app, self.name):
            return False, REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """arXiv preprints matching ``query`` first submitted in the window, in arXiv's relevance order.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        Not available (``available``): ``not_enabled`` with its reason, no
        request. A query with no usable words: ``searched`` with no hits and
        ``NOTES``, no request, nothing cached. A cached answer for the same
        request, window and limit (``CACHE_TTL_S``): that result, no request.
        Otherwise exactly one request, ``GET QUERY_URL`` with ``_params``,
        ``kind="other"``, ``follow_redirects=False``, under ``_REQUEST_LOCK``.

        Each Atom ``entry`` maps to ``Hit(page=Page(url, host_of(url),
        title=clean_text(title), snippet=cut_words(clean_text(summary),
        cfg.quote_max_words), source="arxiv", capture_ts=None, dateline=None,
        date_basis="unknown", replay_url=None, digest=None), lane="arxiv",
        score=(n - i) / n, extra={"doi": ...} plus item_extra(submitted,
        "submitted"))``; ``url`` from ``_page_url`` (an entry without one is
        dropped); ``submitted`` is ``to_iso`` of ``published``; an entry whose
        date does not overlap the window is dropped (with a bound, an undated
        entry too). De-duplicated by ``url_key`` (first wins), at most
        ``limit``, in the answer's order. ``evidence_date`` stays None.

        Statuses: a ``PastsearchError`` from ``app.net`` gives
        ``result_from_exception``; 403 holds the host for ``BLOCK_HOLD_S``
        (``upstream_cooldown``, ``REASON_BLOCKED``); 503 holds it for
        ``BUSY_HOLD_S`` (``REASON_BUSY``); any other status other than 200,
        every 3xx included, gives ``error`` with ``reason_http``; a body that
        is not an Atom feed gives ``error`` with ``reason_unreadable``. Only
        ``searched`` results are cached. Never raises for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count, app.wall_clock())
        if params is None:
            return LaneResult([], "searched", window=pair, notes=list(NOTES))
        key = request_key(self.name, QUERY_URL, params, pair, count)
        cache = cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            with _REQUEST_LOCK:
                response = app.net.get(
                    QUERY_URL, params=params, kind="other", follow_redirects=False
                )
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 403:
            return hold_result(app, HOST, BLOCK_HOLD_S, REASON_BLOCKED)
        if status == 503:
            return hold_result(app, HOST, BUSY_HOLD_S, REASON_BUSY)
        if status != 200:
            return LaneResult([], "error", reason_http(SERVICE, status))
        root = parse_xml(response.content)
        if root is None or not isinstance(root.tag, str) or local_name(root) != "feed":
            return LaneResult([], "error", reason_unreadable(SERVICE))
        entries = _children(root, "entry")
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(entries)
        for position, entry in enumerate(entries):
            if len(hits) == count:
                break
            hit = self._hit(entry, window, (total - position) / total)
            if hit is None:
                continue
            url_id = url_key(hit.page.url)
            if url_id in seen:
                continue
            seen.add(url_id)
            hits.append(hit)
        result = LaneResult(hits, "searched", window=pair, notes=list(NOTES))
        cache.put(key, result, CACHE_TTL_S)
        return result

    def _hit(self, entry: etree._Element, window: Window, score: float) -> Hit | None:
        """The hit of one Atom entry, or None when the entry is dropped."""
        url = _page_url(entry)
        if url is None or not url_key(url):
            return None
        submitted = _submitted(entry)
        if not overlaps(window, submitted):
            return None
        page = Page(
            url,
            host_of(url),
            title=clean_text(_first_text(entry, "title")),
            snippet=cut_words(
                clean_text(_first_text(entry, "summary")), self._app.cfg.quote_max_words
            ),
            source="arxiv",
            capture_ts=None,
            dateline=None,
            date_basis="unknown",
            replay_url=None,
            digest=None,
        )
        extra: dict[str, Any] = {}
        doi = _doi(entry)
        if doi is not None:
            extra["doi"] = doi
        extra.update(item_extra(submitted, "submitted"))
        return Hit(page=page, lane="arxiv", score=score, extra=extra)
