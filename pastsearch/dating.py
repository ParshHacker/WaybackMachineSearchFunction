"""One dating contract for the whole project: period labels and evidence intervals.

Every part of pastsearch that says how a page stands to a period of time (the
search tiers, the extractive answer, the librarian's sections, the evaluation
scorer) asks this module, so a label means the same thing everywhere
(DESIGN.md section 2, invariants 2 and 3).

Three dates, never merged
    ``dateline`` is when the page says it was written, ``capture_ts`` when an
    archive copied it, and an evidence date (a bookmark, a directory listing, a
    citation, a post that links it) when a person or a link pointed at it. A
    date in the page's address is a hint of its own, weaker than all of these.
    Each means something different. One signal never upgrades another: a 2006
    bookmark plus a 2014 capture does not make the 2014 text "from 2006".

Period labels
    ``period_label`` places one (dateline, capture) pair against a window and
    gives one of seven labels, strongest first ``PERIOD_ORDER``. Rows are where
    the capture falls, columns where the dateline falls:

                           no dateline  before window  in window  after window
        capture before     B            B              U          U
        capture in         P2           E              P1         U
        capture after      L            L              P3         L

    The U cells cannot hold a real page: there the dateline is later than the
    capture, which the first rule already makes U. Only P1, P2 and E are period
    evidence. P3 (dated in the window, but only a later copy is held) goes in a
    section of its own and never in the period section.

Choices where the design is silent (each picks the weaker label)
    - A missing capture gives U whatever the dateline. The table has no row for
      it, and P3 would claim that a later copy is held when none is.
    - A date that straddles a window bound (a dateline day cut by a mid-day
      bound, a dateline or capture known only to the month or year) takes the
      weakest label among the cells it could fall in. Only readings in which
      the page was written no later than it was copied count, the same rule
      that makes the U cells unreachable: a dateline reaches no later than the
      capture, and a capture no earlier than the dateline's day. For exact
      captures, day datelines and whole-day windows exactly one cell is left,
      and the label is the table's.
    - A dateline that carries a time of day and an explicit zone (``Z`` or an
      offset) is that instant: later than the capture by any amount gives U,
      and a mid-day window bound places it by its own instant. Any other
      dateline (a date, or a time with no zone, whose zone is unknown) is read
      by its whole UTC day, so a page dated the day of its capture is never U.

What this module must never do: call a model, touch the network or the disk,
read the clock, raise on a page's own dates (bad page dates give U), or
present a later capture as period evidence.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pastsearch.util import DateLike, parse_date, to_iso

__all__ = [
    "INTERVAL_BASES",
    "PERIOD_EVIDENCE",
    "PERIOD_ORDER",
    "Interval",
    "PeriodLabel",
    "interval_for",
    "is_period_evidence",
    "label_text",
    "period_label",
    "weakest",
]

PeriodLabel = Literal["P1", "P2", "E", "P3", "B", "L", "U"]

# Strongest first. A claim sits under the weakest label among its evidence.
PERIOD_ORDER: tuple[PeriodLabel, ...] = ("P1", "P2", "E", "P3", "B", "L", "U")

# The only labels that count as evidence of what was written in the period.
PERIOD_EVIDENCE: tuple[PeriodLabel, ...] = ("P1", "P2", "E")

# What an Interval's date rests on, strongest first. "post" (a forum or news
# post that links the page) is the fourth human signal of ``models.Hit``.
INTERVAL_BASES: tuple[str, ...] = (
    "dateline",
    "capture",
    "bookmark",
    "listing",
    "citation",
    "post",
    "url_date",
    "unknown",
)

# The values ``evidence_basis`` may take, as in ``models.Hit`` (``models.EVIDENCE_BASES``).
# Each such date says only that the page existed by then.
_SIGNAL_BASES: tuple[str, ...] = ("bookmark", "listing", "citation", "post")

_RANK: dict[str, int] = {label: rank for rank, label in enumerate(PERIOD_ORDER)}
_SECOND = timedelta(seconds=1)

# DESIGN.md section 2, invariant 3: _TABLE[capture position][dateline position].
# fmt: off
_TABLE: dict[str, dict[str, PeriodLabel]] = {
    "before": {"none": "B",  "before": "B", "in": "U",  "after": "U"},
    "in":     {"none": "P2", "before": "E", "in": "P1", "after": "U"},
    "after":  {"none": "L",  "before": "L", "in": "P3", "after": "L"},
}
# fmt: on

_LABEL_TEXT: dict[str, str] = {
    "P1": "The page is dated inside the period, and this copy was made inside it too.",
    "P2": "This copy was made inside the period; the page gives no date of its own.",
    "E": (
        "The page is dated before the period and this copy was made inside it, "
        "so this text existed during the period."
    ),
    "P3": (
        "The page says it was written in the period, but only a later copy is held, "
        "so the text may have changed."
    ),
    "B": (
        "This copy was made before the period, and it is not known whether the page "
        "was still online during it."
    ),
    "L": (
        "This copy was made after the period, and the page gives no date inside it, "
        "so it does not show what was written then."
    ),
    "U": (
        "The dates are missing, unreadable or in conflict, so this page cannot be "
        "placed in the period."
    ),
}

_EVIDENCE_TEXT: dict[str, str] = {
    "bookmark": (
        "Someone bookmarked it on {date}, which shows only that the page existed then, "
        "not what it said."
    ),
    "listing": (
        "A directory listed it by {date}, which shows only that the page existed then, "
        "not what it said."
    ),
    "citation": (
        "It was cited on {date}, which shows only that the page existed then, not what it said."
    ),
    "post": (
        "A post linked to it on {date}, which shows only that the page existed then, "
        "not what it said."
    ),
    "url_date": (
        "Its address carries the date {date}, a hint about when it was written, "
        "not a reading of the page."
    ),
}

# Record fields that carry one basis each; ``evidence_date`` with
# ``evidence_basis`` can carry any of _SIGNAL_BASES.
_EVIDENCE_FIELDS: dict[str, str] = {"first_bookmarked": "bookmark", "url_date": "url_date"}

_Span = tuple[datetime, datetime]

# An ISO-8601 instant with a time of day and an explicit zone ("Z" or an offset).
_ZONED_INSTANT_RE = re.compile(
    r"\s*[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
    r"\s*(?:Z|[+-][0-9]{2}(?::?[0-9]{2})?)\s*",
    re.IGNORECASE,
)


# ------------------------------------------------------------------ helpers


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _span(value: object) -> _Span | None:
    """The first and last whole second of the period a value names, or None if unreadable.

    An instant gives itself twice; ``2009`` gives the whole year.
    """
    first = parse_date(value)  # type: ignore[arg-type]
    last = parse_date(value, end=True)  # type: ignore[arg-type]
    if first is None or last is None:
        return None
    return first.replace(microsecond=0), last.replace(microsecond=0)


def _day_span(value: object) -> _Span | None:
    """As ``_span``, widened to whole UTC days: how a dateline or a bookmark is read."""
    span = _span(value)
    if span is None:
        return None
    first, last = span
    return first.replace(hour=0, minute=0, second=0), _end_of_day(last)


def _end_of_day(when: datetime) -> datetime:
    return when.replace(hour=23, minute=59, second=59, microsecond=0)


def _is_zoned_instant(value: object) -> bool:
    """True for a dateline that names its own instant: a time of day with an explicit zone.

    ``2009-06-15T20:00:00Z``, ``2009-06-16T01:00:00+05:00`` and an aware
    ``datetime`` are; a date, a month, a year, a 14-digit timestamp and a time
    with no zone (whose zone is unknown, so it may lie on either side of a
    UTC midnight) are not.
    """
    if isinstance(value, datetime):
        return value.utcoffset() is not None
    return isinstance(value, str) and _ZONED_INSTANT_RE.fullmatch(value) is not None


def _window(window_from: DateLike, window_to: DateLike) -> tuple[datetime | None, datetime | None]:
    """The window's first and last whole second, None for an open side.

    The rules are those of ``util.in_window`` and the store: a blank bound is
    open, the upper bound is the end of the period it names, and an upper bound
    at exactly midnight means the whole of that day.
    """
    low = high = None
    if not _blank(window_from):
        start = parse_date(window_from)
        if start is None:
            raise ValueError(f"window_from is not a readable date: {window_from!r}")
        low = start.replace(microsecond=0)
    if not _blank(window_to):
        stop = parse_date(window_to, end=True)
        if stop is None:
            raise ValueError(f"window_to is not a readable date: {window_to!r}")
        if (stop.hour, stop.minute, stop.second, stop.microsecond) == (0, 0, 0, 0):
            stop = _end_of_day(stop)
        high = stop.replace(microsecond=0)
    if low is not None and high is not None and low > high:
        raise ValueError(f"the window ends before it starts: {window_from!r} to {window_to!r}")
    return low, high


def _parts(span: _Span, low: datetime | None, high: datetime | None) -> dict[str, _Span]:
    """The non-empty parts of ``span`` before, inside and after the window."""
    first, last = span
    parts: dict[str, _Span] = {}
    if low is not None and first < low:
        parts["before"] = (first, min(last, low - _SECOND))
    inside_first = first if low is None else max(first, low)
    inside_last = last if high is None else min(last, high)
    if inside_first <= inside_last:
        parts["in"] = (inside_first, inside_last)
    if high is not None and last > high:
        parts["after"] = (max(first, high + _SECOND), last)
    return parts


def _check_label(label: object) -> str:
    if not isinstance(label, str) or label not in _RANK:
        raise ValueError(f"not a period label: {label!r}; expected one of {PERIOD_ORDER}")
    return label


def _page_like(value: object) -> bool:
    return hasattr(value, "capture_ts") or hasattr(value, "dateline")


def _getter(record: object) -> Callable[[str], Any]:
    """A field reader for a mapping, a ``models.Page``, a ``models.Hit`` or a page-like object.

    A field the object lacks is looked up on its ``page`` (a Hit holds its page
    there), so a Hit's capture and dateline come from its page and its
    evidence date from the Hit itself.
    """
    if isinstance(record, Mapping):
        return record.get
    page = getattr(record, "page", None)
    if not (_page_like(record) or _page_like(page)):
        raise ValueError(f"a record must be a mapping or a page-like object, got {record!r}")

    def get(name: str) -> Any:
        if hasattr(record, name):
            return getattr(record, name)
        return getattr(page, name, None)

    return get


def _evidence(get: Callable[[str], Any]) -> list[tuple[str, object]]:
    """Every (basis, value) evidence signal the record carries, strongest basis first."""
    found: list[tuple[str, object]] = []
    for field, basis in _EVIDENCE_FIELDS.items():
        value = get(field)
        if not _blank(value):
            found.append((basis, value))
    value = get("evidence_date")
    if not _blank(value):
        basis = get("evidence_basis")
        if not _blank(basis):
            if basis not in _SIGNAL_BASES:
                raise ValueError(f"evidence_basis must be one of {_SIGNAL_BASES}, got {basis!r}")
            found.append((basis, value))
    found.sort(key=lambda item: INTERVAL_BASES.index(item[0]))  # stable: named fields first
    return found


def _describe(span: _Span) -> str:
    """The span as plain text: the day, or the month or year when that is all it names."""
    first, last = span
    if (first.year, first.month, first.day) == (last.year, last.month, last.day):
        return f"{first.year:04d}-{first.month:02d}-{first.day:02d}"
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.year:04d}-{first.month:02d}"
    if first.year == last.year:
        return f"{first.year:04d}"
    return f"{first.year:04d} to {last.year:04d}"


def _dates_sentence(get: Callable[[str], Any]) -> str:
    parts: list[str] = []
    dateline = get("dateline")
    if not _blank(dateline):
        span = _day_span(dateline)
        parts.append("page date unreadable" if span is None else f"page dated {_describe(span)}")
    capture = get("capture_ts")
    if _blank(capture):
        parts.append("no capture time held")
    else:
        span = _span(capture)
        parts.append("copy date unreadable" if span is None else f"copy made {_describe(span)}")
    text = "; ".join(parts)
    return text[0].upper() + text[1:] + "."


# --------------------------------------------------------------- public API


def period_label(
    dateline: object, capture_ts: object, window_from: DateLike, window_to: DateLike
) -> PeriodLabel:
    """The period label of one (dateline, capture) pair against a window (invariant 3).

    ``dateline`` and ``capture_ts`` are anything ``util.parse_date`` reads, or
    None or a blank string for "missing". The window bounds are inclusive; None
    or blank leaves a side open, a partial bound names the start (lower) or the
    end (upper) of its period, and an upper bound at exactly midnight UTC means
    that whole day, as in ``util.in_window``. Times are compared to the second.

    A dateline is read by its UTC day (or the month or year it names), unless
    it carries a time of day with an explicit zone, when it is that instant.
    First rule: a dateline later than the end of the capture's day (for an
    instant: later than the capture), or a dateline or capture that is present
    but unreadable, gives "U". A missing capture gives
    "U" too. Otherwise the label is the design's table cell; a date that could
    fall in more than one cell gets the weakest of them.

    The function is total over the page's own dates: it never raises for them
    and always returns one of ``PERIOD_ORDER``. The window is the caller's
    request, not evidence: a bound that is present but unreadable, or a window
    that ends before it starts, raises ``ValueError``.
    """
    low, high = _window(window_from, window_to)
    if _blank(capture_ts):
        return "U"
    capture = _span(capture_ts)
    if capture is None:
        return "U"
    dated: _Span | None = None
    if not _blank(dateline):
        zoned = _is_zoned_instant(dateline)
        dated = _span(dateline) if zoned else _day_span(dateline)
        latest = capture[1] if zoned else _end_of_day(capture[1])
        if dated is None or dated[0] > latest:
            return "U"

    labels: list[PeriodLabel] = []
    for capture_pos, (_, copied_by) in _parts(capture, low, high).items():
        if dated is None:
            labels.append(_TABLE[capture_pos]["none"])
            continue
        for dateline_pos, (written_from, _) in _parts(dated, low, high).items():
            if written_from <= copied_by:  # a page is written before it is copied
                labels.append(_TABLE[capture_pos][dateline_pos])
    return weakest(labels)


def weakest(labels: Iterable[str]) -> PeriodLabel:
    """The weakest label present, by ``PERIOD_ORDER``; an empty input gives "U".

    A claim sits under the weakest label among its evidence, so one later
    source demotes it. An unknown label, or a single string passed instead of a
    collection, raises ``ValueError``.
    """
    if isinstance(labels, str):
        raise ValueError(f"weakest() takes a collection of labels, not one label: {labels!r}")
    rank = -1
    for label in labels:
        rank = max(rank, _RANK[_check_label(label)])
    return "U" if rank < 0 else PERIOD_ORDER[rank]


def is_period_evidence(label: str) -> bool:
    """True for P1, P2 and E, the only labels that show what was written in the period.

    P3 is not period evidence. An unknown label raises ``ValueError``.
    """
    return _check_label(label) in PERIOD_EVIDENCE


def label_text(label: str, record: object = None) -> str:
    """One short plain sentence for people that says what ``label`` means.

    The sentence never claims more than the label supports. With a ``record``
    (anything ``interval_for`` reads) it is followed by the dates the record
    holds, and by one sentence for each bookmark, listing, citation, post or
    address date, saying what such a date does not show: a human signal shows
    only that the page existed then, never what it said. An unknown label, a
    record that is neither a mapping nor page-like, or an unknown
    ``evidence_basis`` raises ``ValueError``.
    """
    text = _LABEL_TEXT[_check_label(label)]
    if record is None:
        return text
    get = _getter(record)
    sentences = [text, _dates_sentence(get)]
    for basis, value in _evidence(get):
        span = _day_span(value)
        if span is not None:
            sentences.append(_EVIDENCE_TEXT[basis].format(date=_describe(span)))
    return " ".join(sentences)


@dataclass(frozen=True)
class Interval:
    """The span of time one dated signal supports, and what that signal is.

    ``lo`` and ``hi`` are aware datetimes (converted to UTC) or None for an
    open side, with ``lo <= hi``; ``basis`` is one of ``INTERVAL_BASES``.
    ``"unknown"`` means no dated signal, and then both bounds are None; any
    other basis needs at least one bound. Bad values raise ``ValueError``.
    """

    lo: datetime | None
    hi: datetime | None
    basis: str = "unknown"

    def __post_init__(self) -> None:
        if self.basis not in INTERVAL_BASES:
            raise ValueError(f"Interval.basis must be one of {INTERVAL_BASES}, got {self.basis!r}")
        for name in ("lo", "hi"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(
                    f"Interval.{name} must be an aware datetime or None, got {value!r}"
                )
            object.__setattr__(self, name, value.astimezone(UTC))
        if self.lo is not None and self.hi is not None and self.lo > self.hi:
            raise ValueError(f"Interval ends before it starts: {self.lo} > {self.hi}")
        dated = self.lo is not None or self.hi is not None
        if self.basis == "unknown" and dated:
            raise ValueError("an Interval with basis 'unknown' has no dates")
        if self.basis != "unknown" and not dated:
            raise ValueError(f"an Interval with basis {self.basis!r} needs a date")

    def to_dict(self) -> dict[str, str | None]:
        """A JSON-ready dict: ``lo`` and ``hi`` as ``YYYY-MM-DDTHH:MM:SSZ`` (or None) and ``basis``."""
        return {"lo": to_iso(self.lo), "hi": to_iso(self.hi), "basis": self.basis}


def interval_for(record: object) -> Interval:
    """The interval the record's strongest dated signal supports, from that signal alone.

    ``record`` is a mapping (such as ``Hit.to_dict()``), a ``models.Page``, a
    ``models.Hit`` (its page's fields are read through ``hit.page``) or any
    object with the page's fields; anything else raises ``ValueError``.
    Fields read, strongest first:

    - ``dateline``: the UTC day it falls on (the month or year if that is all
      it names). Ignored when it is later than the capture's day, as the store
      and ``extract`` drop it.
    - ``capture_ts``: the exact instant, to the second.
    - ``first_bookmarked`` (basis ``"bookmark"``), or ``evidence_date`` with
      ``evidence_basis`` ``"bookmark"``, ``"listing"``, ``"citation"`` or
      ``"post"``: the day. A ``first_bookmarked`` field wins over an
      ``evidence_date`` with the same basis.
    - ``url_date``: the period the address names (``/2009/05/`` gives May).

    A blank or unreadable value is no signal. An ``evidence_date`` with no
    basis is ignored, since its meaning is unknown; any other basis raises
    ``ValueError``. With no signal the result is
    ``Interval(None, None, "unknown")``. Signals are never combined: a 2006
    bookmark and a 2014 capture give the 2014 capture, never a span from 2006.
    """
    get = _getter(record)
    evidence = _evidence(get)  # validates evidence_basis even when it is not used
    raw_capture = get("capture_ts")
    capture = None if _blank(raw_capture) else _span(raw_capture)
    raw_dateline = get("dateline")
    if not _blank(raw_dateline):
        dated = _day_span(raw_dateline)
        if dated is not None and (capture is None or dated[0] <= _end_of_day(capture[1])):
            return Interval(dated[0], dated[1], "dateline")
    if capture is not None:
        return Interval(capture[0], capture[1], "capture")
    for basis, value in evidence:
        span = _day_span(value)
        if span is not None:
            return Interval(span[0], span[1], basis)
    return Interval(None, None, "unknown")
