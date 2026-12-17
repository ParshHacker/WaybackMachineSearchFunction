"""The Arquivo.pt lane: full-text search of the Portuguese web archive (TextSearch API).

One search is one GET of ``https://arquivo.pt/textsearch`` through
``app.net`` (kind ``other``), which paces arquivo.pt at
``cfg.arquivo_per_second`` (1/s by default; the published limit is 250 per
60 s per address, and offenders are blocked for good), spends the daily
``arquivo`` counter, and holds the host after a 429. The lane never retries,
never opens a request budget, and never lets a ``PastsearchError`` out: a
refusal or failure becomes a ``LaneResult`` with no hits.

Every hit is a capture Arquivo.pt holds: a page with its capture time
(``date_basis="capture"``), its replay link on arquivo.pt and, in
``extra["raw_url"]``, the link to the raw bytes. Arquivo's own digest is a
different hash from the store's and is not kept.

This module must never send more than one request per search, never copy a
field of the answer into a hit beyond those listed in ``ArquivoLane.search``
(no person identifier can come in that way), and never put the text of an
exception, or the address of a request, into a reason.
"""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING, Any

from pastsearch.lanes import (
    REASON_DISABLED,
    LaneResult,
    Window,
    check_search_args,
    result_from_exception,
)
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.util import DateLike, host_of, to_iso, url_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "ARQUIVO_HOST",
    "MAX_ITEMS",
    "REASON_UNREADABLE",
    "TEXTSEARCH_URL",
    "ArquivoLane",
    "clean_text",
]

TEXTSEARCH_URL = "https://arquivo.pt/textsearch"
ARQUIVO_HOST = "arquivo.pt"
# The API's own ceiling of items per request (BRIEF_CORRECTIONS).
MAX_ITEMS = 500
REASON_UNREADABLE = "Arquivo.pt answer could not be read"

_TAG_RE = re.compile(r"<[^>]*>")
_TS14_RE = re.compile(r"[0-9]{14}")
_WEB_URL_RE = re.compile(r"https?://", re.IGNORECASE)


def clean_text(value: object) -> str | None:
    """Title or snippet text of an answer: HTML tags stripped, entities unescaped, whitespace collapsed.

    Not text, or nothing left: None.
    """
    if not isinstance(value, str):
        return None
    text = " ".join(html.unescape(_TAG_RE.sub("", value)).split())
    return text or None


def _web_url(value: object) -> str | None:
    """``value`` when it is an ``http(s)://`` address with a host, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _WEB_URL_RE.match(text) or not host_of(text):
        return None
    return text


def _arquivo_link(value: object) -> str | None:
    """``value`` when it is an ``http(s)://`` address on arquivo.pt (or a subdomain), else None.

    A replay or raw link that points anywhere else is not passed on.
    """
    text = _web_url(value)
    if text is None:
        return None
    host = host_of(text)
    if host != ARQUIVO_HOST and not host.endswith("." + ARQUIVO_HOST):
        return None
    return text


def _capture_ts(value: object) -> str | None:
    """ISO capture time of a 14-digit ``tstamp`` (text or whole number); None when unreadable."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not _TS14_RE.fullmatch(value.strip()):
        return None
    return to_iso(value.strip())


def _params(query: str, window: Window, limit: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: q, from, to, maxItems, prettyPrint (open sides left out).

    ``from`` and ``to`` are the window's 14-digit timestamps; ``maxItems`` is
    ``min(limit, MAX_ITEMS)``. No ``type`` or ``offset`` is sent.
    """
    start, end = window.ts14()
    pairs: list[tuple[str, str | None]] = [
        ("q", query),
        ("from", start),
        ("to", end),
        ("maxItems", str(min(limit, MAX_ITEMS))),
        ("prettyPrint", "false"),
    ]
    return [(key, value) for key, value in pairs if value is not None]


def _is_html(item: dict[str, Any]) -> bool:
    """False only when the item names a MIME type and it does not contain "html"."""
    mime = item.get("mimeType")
    if mime is None:
        return True
    return isinstance(mime, str) and "html" in mime.lower()


class ArquivoLane:
    """The ``arquivo`` search lane (source id ``arquivo``; remote).

    Built with the app (``ArquivoLane(app)``); the constructor only keeps it.
    """

    name = "arquivo"
    source_id = "arquivo"
    remote = True

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """``(False, REASON_DISABLED)`` when ``cfg.enable_arquivo`` is off, else ``(True, "")``."""
        if not app.cfg.enable_arquivo:
            return False, REASON_DISABLED
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Arquivo.pt's captures that match ``query`` in the window, in the order it ranks them.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``). Otherwise exactly one request,
        ``GET TEXTSEARCH_URL`` with the parameters ``q, from, to, maxItems,
        prettyPrint`` in that order (``from`` and ``to`` the window's 14-digit
        timestamps, left out for an open side; ``maxItems`` ``min(limit, 500)``), unless the lane is
        turned off (``not_enabled``, no request).

        Each item of ``response_items`` that has an ``http(s)`` ``originalURL``,
        a 14-digit ``tstamp`` whose capture time is in the window and, when it
        names a ``mimeType``, one containing ``html``, becomes ``Hit(page=
        Page(originalURL, host_of(originalURL), title=clean_text(title),
        snippet=clean_text(snippet), source="arquivo",
        capture_ts=to_iso(tstamp), date_basis="capture",
        replay_url=linkToArchive, digest=None), lane="arquivo", score=(n - i) /
        n, extra={"raw_url": linkToOriginalFile})``, ``i`` being the item's
        place in the answer and ``n`` the number of items. Links that are not
        on arquivo.pt are left out. Hits are de-duplicated by ``url_key`` (the
        first wins), at most ``limit``, in the answer's order; the result's
        ``window`` is the window's pair of dates.

        A ``PastsearchError`` from ``app.net`` (offline, a hold or a 429,
        the daily ``arquivo`` limit, a time-out, a failed connection) becomes
        ``result_from_exception``. A non-200 answer gives ``error`` with
        ``"Arquivo.pt answered HTTP <code>"``; an answer that is not the
        expected JSON gives ``error`` with ``REASON_UNREADABLE``. Never raises
        for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        if not self.available(self._app)[0]:
            return LaneResult([], "not_enabled", REASON_DISABLED, window=pair)
        try:
            response = self._app.net.get(
                TEXTSEARCH_URL, params=_params(text, window, count), kind="other"
            )
        except PastsearchError as exc:
            return result_from_exception(exc)
        if response.status_code != 200:
            return LaneResult([], "error", f"Arquivo.pt answered HTTP {response.status_code}")
        try:
            data = json.loads(response.content)
        except (ValueError, RecursionError):
            return LaneResult([], "error", REASON_UNREADABLE)
        items = data.get("response_items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return LaneResult([], "error", REASON_UNREADABLE)
        hits: list[Hit] = []
        seen: set[str] = set()
        total = len(items)
        for position, item in enumerate(items):
            if len(hits) == count:
                break
            hit = self._hit(item, window, (total - position) / total)
            if hit is None:
                continue
            key = url_key(hit.page.url)
            if key in seen:
                continue
            seen.add(key)
            hits.append(hit)
        return LaneResult(hits, "searched", window=pair)

    @staticmethod
    def _hit(item: object, window: Window, score: float) -> Hit | None:
        """The hit of one answer item, or None when the item is dropped."""
        if not isinstance(item, dict) or not _is_html(item):
            return None
        url = _web_url(item.get("originalURL"))
        capture_ts = _capture_ts(item.get("tstamp"))
        if url is None or not url_key(url) or capture_ts is None:
            return None
        if not window.contains(capture_ts):
            return None
        page = Page(
            url,
            host_of(url),
            title=clean_text(item.get("title")),
            snippet=clean_text(item.get("snippet")),
            source="arquivo",
            capture_ts=capture_ts,
            date_basis="capture",
            replay_url=_arquivo_link(item.get("linkToArchive")),
            digest=None,
        )
        extra: dict[str, Any] = {}
        raw_url = _arquivo_link(item.get("linkToOriginalFile"))
        if raw_url is not None:
            extra["raw_url"] = raw_url
        return Hit(page=page, lane="arquivo", score=score, extra=extra)
