"""The Gallica lane: French books, press and documents of the Bibliothèque nationale de France, by date.

One search is one GET of Gallica's SRU search address
(``https://openapi.bnf.fr/recherche/sru/gallica/1.0.0/sru``) through
``app.net`` (kind ``other``, ``follow_redirects=False``), with a CQL query
that asks for the question's words and, for each bound the window has, a
range on ``dc.date``. ``app.net`` paces the ``gallica`` group (one request
every 7 seconds by default, never above 0.16 a second, under the published
10 a minute per address), spends the daily ``gallica`` counter (300 a day)
and holds the host after a 429. Answers are kept 24 hours in the App's
in-memory lane cache (``remote_common.cache_for``), never on disk. The lane
never retries, never opens a request budget, never follows a redirect and
never lets a ``PastsearchError`` out: a refusal or failure becomes a
``LaneResult`` with no hits.

A hit is a pointer to Gallica's own record of a document
(``https://gallica.bnf.fr/ark:/...``), with the record's title, its document
type in ``extra["item_type"]`` and, in ``extra["item_date"]`` (kind
``dated``), the date the catalogue records for the document (``dc.date``),
at the precision the record gives. It is not a capture of a web page: no
capture time, no dateline, no evidence date, a period label of U, and it
never counts as period evidence.

Attribution. BnF descriptive metadata is under the Licence Ouverte, which
asks that the source be kept and the retrieval date recorded. Every
``searched`` result carries the note ``("attribution", "Gallica metadata:
source Bibliothèque nationale de France, retrieved YYYY-MM-DD")``, the day
being the UTC day of ``app.wall_clock()`` when the answer was retrieved; a
result served from the cache keeps the day it was first retrieved, which is
the day its metadata came from BnF. The notes reach each answer's coverage
through ``LaneResult.notes``.

Documentation (design/TRACKD_CONTRACT.md section 6.4):
https://api.bnf.fr/index.php/fr/api-gallica-de-recherche. The engineer of
this lane did not read that page: the build rules for this step forbade any
call to an outside service, documentation pages included. The lane is coded
to the contract, whose research read on 2026-12-16 the address, plain GET
requests with a CQL query, no key or registration, the range form
``dc.date >= "1898" and dc.date <= "1900"``, and that index names are
case-sensitive (an unknown one gives HTTP 400). These items stay unconfirmed
until the operator's first live call (``pastsearch lane-check``) or a
reading of the page settles them: the SRU version ``1.2``; the parameter
names ``operation``, ``version``, ``query``, ``maximumRecords`` and
``startRecord``; the ceiling of 50 records a request; the index ``gallica``
and the relation ``all``; and the Dublin Core element names ``identifier``,
``title``, ``date`` and ``type`` inside each ``recordData``.

This module must never send more than one request per search, never send
anything to gallica.bnf.fr or to any address found in an answer, never copy
a creator, contributor, publisher or any other field of a record beyond those
listed in ``GallicaLane.search`` into a hit, never expand an entity of an
answer, and never put the text of an exception, a URL or the query into a
reason or a note.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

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
    from lxml.etree import _Element

    from pastsearch.app import App

__all__ = [
    "CACHE_TTL_S",
    "HOST",
    "ITEM_DATE_KIND",
    "NOTES",
    "PAGE_MAX",
    "SERVICE",
    "SRU_URL",
    "GallicaLane",
]

SRU_URL = "https://openapi.bnf.fr/recherche/sru/gallica/1.0.0/sru"
HOST = "openapi.bnf.fr"
SERVICE = "Gallica"
# The most records one request asks for [U: the ceiling was not read].
PAGE_MAX = 50
# Answers are kept in the App's in-memory lane cache this long.
CACHE_TTL_S = rc.CACHE_TTL_S
# What kind of date a record's dc.date is (remote_common.ITEM_DATE_KINDS).
ITEM_DATE_KIND = "dated"
# The lane's notes; "{day}" is the UTC day (YYYY-MM-DD) of app.wall_clock() at retrieval.
NOTES: list[tuple[str, str]] = [
    (
        "dates",
        "Gallica: dates are the documents' dates from its catalogue (dc.date); "
        "no archived copy is involved",
    ),
    ("attribution", "Gallica metadata: source Bibliothèque nationale de France, retrieved {day}"),
]

# Where an item address must point: Gallica's own site, an ARK path.
_ITEM_HOST = "gallica.bnf.fr"
_ARK_PREFIX = "/ark:"
# The root element of an SRU answer, and the elements read inside each record.
_ROOT = "searchRetrieveResponse"
_RECORD_DATA = "recordData"
_FIELDS = frozenset({"identifier", "title", "date", "type"})


def _notes(app: App) -> list[tuple[str, str]]:
    """``NOTES`` with the attribution's day filled in from ``app.wall_clock()`` (UTC)."""
    day = datetime.fromtimestamp(app.wall_clock(), UTC).strftime("%Y-%m-%d")
    return [(kind, text.format(day=day)) for kind, text in NOTES]


def _cql(words: str, window: Window) -> str:
    """The CQL query: ``gallica all "<words>"``, then a ``dc.date`` bound for each side the window has.

    ``words`` holds only word characters and single spaces (``query_tokens``),
    so no quote or backslash of the question reaches the query.
    """
    start, end = rc.window_years(window)
    cql = f'gallica all "{words}"'
    if start is not None:
        cql += f' and dc.date >= "{start}"'
    if end is not None:
        cql += f' and dc.date <= "{end}"'
    return cql


def _params(text: str, window: Window, count: int) -> list[tuple[str, str]] | None:
    """The request's parameters, in order; None when the question has no usable word.

    ``operation=searchRetrieve``, ``version=1.2``, ``query=<cql>``,
    ``maximumRecords=min(count, PAGE_MAX)``, ``startRecord=1``. The words are
    ``" ".join(query_tokens(text))``: lower-cased, NFKC-normalised, at most
    ten, each once, accented letters kept.
    """
    tokens = rc.query_tokens(text)
    if not tokens:
        return None
    return [
        ("operation", "searchRetrieve"),
        ("version", "1.2"),
        ("query", _cql(" ".join(tokens), window)),
        ("maximumRecords", str(min(count, PAGE_MAX))),
        ("startRecord", "1"),
    ]


def _element_text(element: _Element) -> str | None:
    """The cleaned text of an element and its children (``clean_text``); None when nothing is left."""
    return rc.clean_text("".join(element.itertext()))


def _ark_url(value: str | None) -> str | None:
    """``value`` when it is an http(s) address on gallica.bnf.fr whose path starts with ``/ark:``."""
    url = rc.url_on(value, _ITEM_HOST)
    if url is None or not url_key(url):
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    return url if path.startswith(_ARK_PREFIX) else None


def _record_fields(record_data: _Element) -> dict[str, Any]:
    """``url``, ``title``, ``date`` and ``item_type`` of one ``recordData``; absent keys were not found.

    Descendants are read by local name, in document order: the first
    identifier that is a Gallica ARK address, the first non-empty title, the
    first date that gives ``source_date(v) or first_year(v)``, and the first
    non-empty type. No other element is read.
    """
    found: dict[str, Any] = {}
    for element in record_data.iter():
        if not isinstance(element.tag, str):
            continue  # a processing instruction or an entity reference: never read
        name = rc.local_name(element)
        if name not in _FIELDS:
            continue
        text = _element_text(element)
        if text is None:
            continue
        if name == "identifier" and "url" not in found:
            url = _ark_url(text)
            if url is not None:
                found["url"] = url
        elif name == "title" and "title" not in found:
            found["title"] = text
        elif name == "date" and "date" not in found:
            date_text = rc.source_date(text) or rc.first_year(text)
            if date_text is not None:
                found["date"] = date_text
        elif name == "type" and "item_type" not in found:
            found["item_type"] = text
    return found


class GallicaLane:
    """The ``gallica`` search lane (source id ``gallica``; remote; key-free).

    Built with the app (``GallicaLane(app)``); the constructor only keeps it.
    """

    name = "gallica"
    source_id = "gallica"
    remote = True
    service = SERVICE
    host = HOST

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """Whether the lane may send a request now, in this order.

        ``(False, REASON_DISABLED)`` when ``cfg.enable_gallica`` is off;
        ``(False, remote_common.REASON_FIRST_CALL)`` until the operator's
        first live call through ``pastsearch lane-check`` is recorded;
        otherwise ``(True, "")``. Sends nothing.
        """
        if not app.cfg.enable_gallica:
            return False, REASON_DISABLED
        if not rc.first_call_done(app, self.name):
            return False, rc.REASON_FIRST_CALL
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Gallica's documents that match ``query`` and whose catalogue date meets the window.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``); nothing is sent then.

        No request when the lane is not available (``not_enabled`` with its
        reason), when the question has no word character (``searched``, no
        hits, the notes), or when the App's lane cache holds the same search
        (same parameters, window pair and limit) from the last 24 hours (the
        cached result, a fresh copy). Otherwise exactly one request, ``GET
        SRU_URL`` with the parameters of ``_params`` in that order.

        The answer must be XML (read by ``remote_common.parse_xml``: no
        entity is expanded, no DTD or network is read) whose root element is
        ``searchRetrieveResponse``; anything else gives ``error`` with
        ``reason_unreadable("Gallica")``. Each element whose local name is
        ``recordData``, in answer order, is one item; ``n`` items, item ``i``
        (0-based) scores ``(n - i) / n``. An item becomes ``Hit(page=Page(url,
        host_of(url), title, snippet=None, source="gallica",
        date_basis="unknown"), lane="gallica", score, extra=...)`` with
        ``url`` its first ``identifier`` on gallica.bnf.fr whose path starts
        with ``/ark:``, ``title`` its first non-empty ``title``, and ``extra``
        ``item_type`` (its first non-empty ``type``) plus ``item_date`` and
        ``item_date_kind="dated"`` from its first ``date`` that
        ``source_date`` or ``first_year`` can read. An item with no such
        address is dropped; so is one whose date does not overlap the window
        (``remote_common.overlaps``), and, when the window has a bound, one
        with no readable date. Hits are de-duplicated by ``url_key`` (the
        first wins), at most ``limit``. No capture time, dateline, replay
        link or evidence date is ever set. The result is ``searched`` with
        the window's pair and the notes (the attribution carrying today's
        UTC day), and it is cached.

        A ``PastsearchError`` from ``app.net`` (offline, a hold or a 429, the
        daily ``gallica`` limit, a time-out, a failed connection) becomes
        ``result_from_exception``. HTTP 403 holds openapi.bnf.fr for an hour
        (``upstream_cooldown``, ``REASON_BLOCKED``); HTTP 503 holds it for
        900 s (``upstream_cooldown``, ``REASON_BUSY``); any other status but
        200, every redirect included, gives ``error`` with
        ``reason_http("Gallica", code)``. Only ``searched`` results are
        cached. Never raises for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        app = self._app
        ok, why = self.available(app)
        if not ok:
            return LaneResult([], "not_enabled", why, window=pair)
        params = _params(text, window, count)
        if params is None:
            return LaneResult([], "searched", window=pair, notes=_notes(app))
        key = rc.request_key(self.name, SRU_URL, params, pair, count)
        cache = rc.cache_for(app)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            response = app.net.get(SRU_URL, params=params, kind="other", follow_redirects=False)
        except PastsearchError as exc:
            return result_from_exception(exc)
        status = response.status_code
        if status == 403:
            return rc.hold_result(app, HOST, rc.BLOCK_HOLD_S, rc.REASON_BLOCKED)
        if status == 503:
            return rc.hold_result(app, HOST, rc.BUSY_HOLD_S, rc.REASON_BUSY)
        if status != 200:
            return LaneResult([], "error", rc.reason_http(SERVICE, status))
        root = rc.parse_xml(response.content)
        if root is None or not isinstance(root.tag, str) or rc.local_name(root) != _ROOT:
            return LaneResult([], "error", rc.reason_unreadable(SERVICE))
        records = [
            element
            for element in root.iter()
            if isinstance(element.tag, str) and rc.local_name(element) == _RECORD_DATA
        ]
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(records)
        for position, record_data in enumerate(records):
            if len(hits) == count:
                break
            hit = self._hit(record_data, window, (total - position) / total)
            if hit is None:
                continue
            seen_key = url_key(hit.page.url)
            if seen_key in seen:
                continue
            seen.add(seen_key)
            hits.append(hit)
        result = LaneResult(hits, "searched", window=pair, notes=_notes(app))
        cache.put(key, result, CACHE_TTL_S)
        return result

    @staticmethod
    def _hit(record_data: _Element, window: Window, score: float) -> Hit | None:
        """The hit of one ``recordData``, or None when the item is dropped."""
        found = _record_fields(record_data)
        url = found.get("url")
        if url is None:
            return None
        date_text = found.get("date")
        if not rc.overlaps(window, date_text):
            return None
        page = Page(
            url,
            host_of(url),
            title=found.get("title"),
            snippet=None,
            source="gallica",
            capture_ts=None,
            dateline=None,
            date_basis="unknown",
            replay_url=None,
            digest=None,
        )
        extra: dict[str, Any] = {}
        if "item_type" in found:
            extra["item_type"] = found["item_type"]
        extra.update(rc.item_extra(date_text, ITEM_DATE_KIND))
        return Hit(
            page=page,
            lane="gallica",
            score=score,
            evidence_date=None,
            evidence_basis=None,
            evidence_count=0,
            extra=extra,
        )
