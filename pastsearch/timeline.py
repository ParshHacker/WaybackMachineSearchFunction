"""Timelines: how many hits fall in each year or month of a window, split by period label.

A timeline answers "when was this talked about, and how well dated is each
part of it" at a glance. Each bucket counts the hits placed in it, per period
label (``dating.PERIOD_ORDER``), so a year full of later copies (``L``) is not
mistaken for a year of period evidence (``P1``, ``P2``, ``E``).

A hit is placed by the first of its dates that falls inside the window: the
page's dateline, then its capture time, then the hit's evidence date (a
Delicious bookmark, an HN post). The three dates stay apart (DESIGN invariant
2): placing a hit by its bookmark date does not change its label.

``timeline`` takes hits the caller has already finished (``lanes.finish_hits``)
or a query string, which it runs against the local store only.

This module must never touch the network, never run a remote lane and never
write anything.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pastsearch.dating import PERIOD_ORDER
from pastsearch.lanes import MAX_LANE_LIMIT, Window, finish_hits, gate_context
from pastsearch.lanes.local import LocalLane
from pastsearch.models import Hit
from pastsearch.util import DateLike, parse_date

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = ["GRAINS", "MAX_BUCKETS", "Bucket", "timeline"]

GRAINS: tuple[str, ...] = ("year", "month")
# More buckets than this is not a timeline anybody can read; ValueError instead.
MAX_BUCKETS = 600

_START_RE = {"year": re.compile(r"[0-9]{4}"), "month": re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")}


@dataclass(frozen=True)
class Bucket:
    """One year (``start`` "YYYY") or month ("YYYY-MM") of a timeline.

    ``counts`` holds every label of ``dating.PERIOD_ORDER``, in that order,
    zeros included; ``total`` is their sum. ``counts`` is copied, so the
    caller's dict is never shared. Raises ``ValueError`` for a ``start`` that
    is not "YYYY" or "YYYY-MM", ``counts`` whose keys are not exactly the
    period labels or whose values are not whole numbers >= 0, or a ``total``
    that is not their sum.
    """

    start: str
    counts: dict[str, int]
    total: int

    def __post_init__(self) -> None:
        if not isinstance(self.start, str) or not any(
            pattern.fullmatch(self.start) for pattern in _START_RE.values()
        ):
            raise ValueError(f"Bucket.start must be 'YYYY' or 'YYYY-MM', got {self.start!r}")
        if not isinstance(self.counts, Mapping) or set(self.counts) != set(PERIOD_ORDER):
            raise ValueError(f"Bucket.counts must hold exactly the labels {PERIOD_ORDER}")
        counts: dict[str, int] = {}
        for label in PERIOD_ORDER:
            value = self.counts[label]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"Bucket.counts[{label!r}] must be a whole number >= 0")
            counts[label] = int(value)
        if isinstance(self.total, bool) or self.total != sum(counts.values()):
            raise ValueError("Bucket.total must be the sum of its counts")
        object.__setattr__(self, "counts", counts)

    def to_dict(self) -> dict[str, Any]:
        """``{"start", "total", "counts"}``, ``counts`` in ``PERIOD_ORDER``; a fresh copy."""
        return {"start": self.start, "total": self.total, "counts": dict(self.counts)}


def _bucket_of(when: datetime, grain: str) -> tuple[int, int]:
    """(year, month) of the bucket ``when`` falls in; month is 1 for the year grain."""
    return (when.year, when.month if grain == "month" else 1)


def _label_of(year: int, month: int, grain: str) -> str:
    return f"{year:04d}" if grain == "year" else f"{year:04d}-{month:02d}"


def _place(hit: Hit, window: Window) -> datetime | None:
    """The first of dateline, capture and evidence date inside ``window``; None when none is."""
    for value in (hit.page.dateline, hit.page.capture_ts, hit.evidence_date):
        if value and window.contains(value):
            return parse_date(value)
    return None


def _check_hits(hits: object) -> list[Hit]:
    if isinstance(hits, bytes | Mapping) or not isinstance(hits, Iterable):
        raise ValueError("hits_or_query must be a list of models.Hit or a query string")
    rows = list(hits)
    for hit in rows:
        if not isinstance(hit, Hit):
            raise ValueError(f"timeline takes models.Hit objects, got {type(hit).__name__}")
    return rows


def timeline(
    hits_or_query: Sequence[Hit] | str,
    date_from: DateLike,
    date_to: DateLike,
    grain: str = "year",
    *,
    app: App | None = None,
    mode: str = "shared",
    limit: int = 500,
) -> list[Bucket]:
    """The hits per year or month of the window, per period label; oldest bucket first.

    ``hits_or_query`` is either hits already finished by the caller
    (``lanes.finish_hits``), counted as they come, or a query string: then
    ``app`` is required, the hits are ``LocalLane(app).search(query,
    date_from, date_to, limit)`` put through ``finish_hits(app, hits,
    window, mode)``, and nothing but the local store is read (no remote
    lane, no request).

    A hit is placed by the first of ``page.dateline``, ``page.capture_ts`` and
    ``evidence_date`` that falls inside the window (``Window.contains``); a
    hit with none inside is not counted. The label counted is ``hit.label``.
    There is one bucket for every year (``grain="year"``) or month
    (``"month"``) from the window's start to its end, inclusive, empty ones
    included. An open side of the window takes the earliest (or latest)
    placed date instead; with an open side and nothing placed the result is
    ``[]``.

    Raises ``ValueError`` for a bad grain, mode or window, a ``limit``
    outside 1..500, a query string without ``app`` (or one the local lane
    refuses: empty, or over 500 characters), hits that are not
    ``models.Hit``, or more than ``MAX_BUCKETS`` buckets. Never touches the
    network.
    """
    if not isinstance(grain, str) or grain not in GRAINS:
        raise ValueError(f"grain must be one of {', '.join(GRAINS)}, got {grain!r}")
    gate_context(mode)  # ValueError for a bad mode
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LANE_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LANE_LIMIT}, got {limit!r}")
    window = Window.of(date_from, date_to)

    if isinstance(hits_or_query, str):
        if app is None:
            raise ValueError("a timeline of a query string needs the app (its local store)")
        result = LocalLane(app).search(hits_or_query, window.raw_from, window.raw_to, limit)
        hits = finish_hits(app, result.hits, window, mode)
    else:
        hits = _check_hits(hits_or_query)

    placed: list[tuple[tuple[int, int], str]] = []
    for hit in hits:
        when = _place(hit, window)
        if when is not None:
            placed.append((_bucket_of(when, grain), hit.label))

    first = _bucket_of(window.start, grain) if window.start is not None else None
    last = _bucket_of(window.end, grain) if window.end is not None else None
    if placed:
        first = first or min(key for key, _ in placed)
        last = last or max(key for key, _ in placed)
    if first is None or last is None:
        return []

    if grain == "year":
        size = last[0] - first[0] + 1
    else:
        size = (last[0] - first[0]) * 12 + (last[1] - first[1]) + 1
    if size > MAX_BUCKETS:
        raise ValueError(f"a timeline of more than {MAX_BUCKETS} buckets; use a larger grain")

    counts: dict[tuple[int, int], dict[str, int]] = {}
    year, month = first
    for _ in range(size):
        counts[(year, month)] = dict.fromkeys(PERIOD_ORDER, 0)
        if grain == "year":
            year += 1
        else:
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    for key, label in placed:
        counts[key][label] += 1
    return [
        Bucket(_label_of(year, month, grain), labels, sum(labels.values()))
        for (year, month), labels in counts.items()
    ]
