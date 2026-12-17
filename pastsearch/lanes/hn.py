"""The Hacker News lane: stories posted with a link, from the Algolia HN Search API (local mode only).

One search is one GET of ``https://hn.algolia.com/api/v1/search`` through
``app.net`` (kind ``other``), which paces the host at ``cfg.hn_per_second``
(1/s by default; the published figure is 10,000 an hour per address), spends
the daily ``hn`` counter, and holds the host after a 429. The window is a
filter on ``created_at_i`` (BRIEF_CORRECTIONS); one request of at most 100
hits never reaches the API's paging cap of about 1,000.

A story is a person's post that links a page: it shows the page existed and
was talked about then (``evidence_basis="post"``, dated by the post), never
what it said, so the page has no capture and no date of its own. Several
posts of one address become one hit that counts them. The content licence is
unstated, so the lane runs in local mode only (``lanes.build`` refuses it in
shared mode) and nothing from it is exported.

This module must never send more than one request per search, never copy the
author, the ``_tags`` or any other field of the answer beyond those listed in
``HNLane.search`` into a hit, never retry, never open a request budget, and
never let a ``PastsearchError`` out.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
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
    "MAX_HITS_PER_PAGE",
    "POPULATION_NOTE",
    "REASON_UNREADABLE",
    "SEARCH_URL",
    "HNLane",
]

SEARCH_URL = "https://hn.algolia.com/api/v1/search"
# The most hits one request asks for.
MAX_HITS_PER_PAGE = 100
REASON_UNREADABLE = "Hacker News search answer could not be read"
# The note every searched result carries (DESIGN invariant 8: who the evidence speaks for).
POPULATION_NOTE: tuple[str, str] = ("population", "Hacker News posters, not the general public")

_WEB_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _params(query: str, window: Window, limit: int) -> list[tuple[str, str]]:
    """The request's parameters, in order: query, tags, numericFilters, hitsPerPage.

    ``numericFilters`` joins ``created_at_i>=<start>`` and
    ``created_at_i<=<end>`` (whole Unix seconds of the window) with ``,``
    and is left out for an open window; ``hitsPerPage`` is ``min(limit, 100)``.
    """
    start, end = window.epoch()
    filters = []
    if start is not None:
        filters.append(f"created_at_i>={start}")
    if end is not None:
        filters.append(f"created_at_i<={end}")
    params = [("query", query), ("tags", "story")]
    if filters:
        params.append(("numericFilters", ",".join(filters)))
    params.append(("hitsPerPage", str(min(limit, MAX_HITS_PER_PAGE))))
    return params


def _whole(value: object) -> int | None:
    """A whole number from JSON (an int, or a float with no fraction); None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _epoch_iso(seconds: int) -> str | None:
    """ISO-8601 UTC text of whole Unix seconds (section 3.1: never ``to_iso(seconds)``)."""
    try:
        return to_iso(_EPOCH + timedelta(seconds=seconds))
    except (OverflowError, ValueError):
        return None


def _web_url(value: object) -> str | None:
    """``value`` stripped when it is an ``http(s)://`` address with a host, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _WEB_URL_RE.match(text) or not url_key(text):
        return None
    return text


def _story_id(value: object) -> str | None:
    """An ``objectID`` as text (Algolia sends text; a whole number is accepted too)."""
    number = _whole(value)
    if number is not None:
        return str(number)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class _Group:
    """The posts of one address, in the order the answer gave them."""

    def __init__(self, position: int, url: str, title: object, story_id: str | None) -> None:
        self.position = position
        self.url = url
        self.title = (title.strip() or None) if isinstance(title, str) else None
        self.story_id = story_id
        self.posts = 0
        self.first_seconds: int | None = None
        self.points = 0
        self.comments = 0

    def add(self, seconds: int, points: object, comments: object) -> None:
        self.posts += 1
        if self.first_seconds is None or seconds < self.first_seconds:
            self.first_seconds = seconds
        self.points += _whole(points) or 0
        self.comments += _whole(comments) or 0


class HNLane:
    """The ``hn`` search lane (source id ``hn``; remote; local mode only by licence).

    Built with the app (``HNLane(app)``); the constructor only keeps it.
    """

    name = "hn"
    source_id = "hn"
    remote = True

    def __init__(self, app: App) -> None:
        """Keep ``app``; nothing is read, opened or sent here."""
        self._app = app

    def available(self, app: App) -> tuple[bool, str]:
        """``(False, REASON_DISABLED)`` when ``cfg.enable_hn`` is off, else ``(True, "")``."""
        if not app.cfg.enable_hn:
            return False, REASON_DISABLED
        return True, ""

    def search(self, query: str, date_from: DateLike, date_to: DateLike, limit: int) -> LaneResult:
        """Pages linked by Hacker News stories that match ``query``, posted in the window.

        ``ValueError`` for a query that is empty after strip or over 500
        characters, a ``limit`` outside 1..500 or a bad window
        (``lanes.check_search_args``). Otherwise exactly one request, ``GET
        SEARCH_URL`` with the parameters ``query, tags=story, numericFilters,
        hitsPerPage`` in that order (``numericFilters`` from the window's
        whole Unix seconds on ``created_at_i``, left out when the window is
        open; ``hitsPerPage`` ``min(limit, 100)``), unless the lane is turned
        off (``not_enabled``, no request).

        Of the answer's ``hits``, a story without an ``http(s)`` ``url`` (Ask
        HN, a text post) or without a whole-number ``created_at_i`` in the
        window is dropped. The rest are grouped by ``url_key(url)``, and each
        group, in order of its first story, gives ``Hit(page=Page(url,
        host_of(url), title=<first title>, source="hn",
        date_basis="unknown"), lane="hn", score=(n - i) / n,
        evidence_date=<earliest created_at_i, ISO>, evidence_basis="post",
        evidence_count=<stories in the group>, extra={"points": <sum>,
        "num_comments": <sum>, "hn_id": <first objectID>})``, ``i`` being the
        place of the group's first story in the answer and ``n`` the number of
        stories. ``hn_id`` is left out when the story has none. No other field
        of the answer (``author``, ``_tags``, ...) is copied. At most
        ``limit`` hits; a ``searched`` result carries ``POPULATION_NOTE`` and
        the window's pair of dates.

        A ``PastsearchError`` from ``app.net`` becomes
        ``result_from_exception``. A non-200 answer gives ``error`` with
        ``"Hacker News search answered HTTP <code>"``; an answer that is not
        the expected JSON gives ``error`` with ``REASON_UNREADABLE``. Never
        raises for the remote's answer.
        """
        text, window, count = check_search_args(query, date_from, date_to, limit)
        bounds = window.to_dict()
        pair = (bounds["from"], bounds["to"])
        if not self.available(self._app)[0]:
            return LaneResult([], "not_enabled", REASON_DISABLED, window=pair)
        try:
            response = self._app.net.get(
                SEARCH_URL, params=_params(text, window, count), kind="other"
            )
        except PastsearchError as exc:
            return result_from_exception(exc)
        if response.status_code != 200:
            return LaneResult(
                [], "error", f"Hacker News search answered HTTP {response.status_code}"
            )
        try:
            data = json.loads(response.content)
        except (ValueError, RecursionError):
            return LaneResult([], "error", REASON_UNREADABLE)
        stories = data.get("hits") if isinstance(data, dict) else None
        if not isinstance(stories, list):
            return LaneResult([], "error", REASON_UNREADABLE)
        groups = self._groups(stories, window)
        total = len(stories)
        hits = [self._hit(group, total) for group in groups[:count]]
        return LaneResult(hits, "searched", window=pair, notes=[POPULATION_NOTE])

    @staticmethod
    def _groups(stories: list[Any], window: Window) -> list[_Group]:
        """The kept stories grouped by ``url_key``, in order of each group's first story."""
        groups: dict[str, _Group] = {}
        for position, story in enumerate(stories):
            if not isinstance(story, dict):
                continue
            url = _web_url(story.get("url"))
            seconds = _whole(story.get("created_at_i"))
            if url is None or seconds is None:
                continue
            posted = _epoch_iso(seconds)
            if posted is None or not window.contains(posted):
                continue
            key = url_key(url)
            group = groups.get(key)
            if group is None:
                group = _Group(position, url, story.get("title"), _story_id(story.get("objectID")))
                groups[key] = group
            group.add(seconds, story.get("points"), story.get("num_comments"))
        return list(groups.values())

    @staticmethod
    def _hit(group: _Group, total: int) -> Hit:
        page = Page(
            group.url, host_of(group.url), title=group.title, source="hn", date_basis="unknown"
        )
        extra: dict[str, Any] = {"points": group.points, "num_comments": group.comments}
        if group.story_id is not None:
            extra["hn_id"] = group.story_id
        first = group.first_seconds if group.first_seconds is not None else 0
        return Hit(
            page=page,
            lane="hn",
            score=(total - group.position) / total,
            evidence_date=_epoch_iso(first),
            evidence_basis="post",
            evidence_count=group.posts,
            extra=extra,
        )
