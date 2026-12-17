"""The search lanes: the window, the one hit pipeline, the lane interface and the registry.

Every search tool asks several lanes (the local store, the Delicious map,
Arquivo.pt, Hacker News) the same question for the same period and merges what
they find. This package holds what they share:

``Window``
    The period a question asks about, read once at a tool's entry point and
    passed on, so every module labels a page the same way (DESIGN invariant 3).
``finish_hits``
    The only place where a hit becomes fit to show: the exclusion ledger
    (invariant 4), the licence gate for the mode (invariant 5), then the
    period label, the voice key and the stable hit id.
``Lane``, ``LaneResult``, ``LanePlan``, ``build``
    What a lane is, what it returns, and the plan of which lanes may run in a
    mode. Licence and mode gating happen in ``build``, in one place, and every
    lane that will not run is still named with its reason, so coverage can say
    what was not searched (invariant 8).
``result_from_exception``
    How a lane turns a failure of a remote service into a result instead of
    raising. Reasons are fixed text, never an exception's message, which can
    hold URLs.

Lane modules are imported lazily by ``build`` (``LANE_CLASSES``), so a missing
or broken lane module fails loudly when it is asked for and never at import of
this package.

This module must never touch the network, never store anything, and never put
the text of an exception into a reason.
"""

from __future__ import annotations

import dataclasses
import importlib
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol

from pastsearch import envelope, licences
from pastsearch.config import MODES
from pastsearch.coverage import LANE_STATUSES
from pastsearch.dating import period_label
from pastsearch.models import Hit, Page
from pastsearch.util import (
    DateLike,
    end_of_day,
    in_window,
    parse_date,
    sha1_b32,
    to_iso,
    to_ts14,
    url_key,
)
from pastsearch.voice import voice_key

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "LANE_CLASSES",
    "LANE_TIMEOUT_S",
    "MAX_LANE_LIMIT",
    "MAX_QUERY_CHARS",
    "PLAN_STATUSES",
    "REASON_DISABLED",
    "REASON_LICENCE",
    "REASON_NOT_INGESTED",
    "Lane",
    "LanePlan",
    "LaneResult",
    "Window",
    "build",
    "check_search_args",
    "finish_hits",
    "gate_context",
    "hit_id_for",
    "hit_key",
    "result_from_exception",
]

# Seconds a tool waits for one lane before it records the lane as timed out.
LANE_TIMEOUT_S = 15.0

# Fixed reasons a lane plan or a lane's ``available`` gives.
REASON_DISABLED = "turned off in the configuration"
REASON_NOT_INGESTED = "no data ingested yet"
REASON_LICENCE = "not served in shared mode (licence)"

# The statuses a LanePlan may have; the two refusals are also coverage.LANE_STATUSES.
PLAN_STATUSES: tuple[str, ...] = ("ready", "not_enabled", "not_ingested")

# Limits every lane's ``search`` checks (contract 5.3).
MAX_QUERY_CHARS = 500
MAX_LANE_LIMIT = 500

# name -> "module:Class"; imported lazily by build(), in this order.
LANE_CLASSES: dict[str, str] = {
    "local": "pastsearch.lanes.local:LocalLane",
    "delicious": "pastsearch.lanes.delicious:DeliciousLane",
    "arquivo": "pastsearch.lanes.arquivo:ArquivoLane",
    "hn": "pastsearch.lanes.hn:HNLane",
}

# result_from_exception: the lane status for each error kind, and its fixed reason.
_STATUS_OF_KIND: Mapping[str, str] = {
    "offline": "skipped_offline",
    "cap_exceeded": "skipped_cap",
    "budget_exhausted": "skipped_budget",
    "upstream_rate_limited": "upstream_cooldown",
    "rate_limited": "rate_limited",
    "timeout": "timeout",
}
_REASON_OF_STATUS: Mapping[str, str] = {
    "skipped_offline": "offline",
    "skipped_cap": "per-answer request cap reached",
    "skipped_budget": "daily request limit reached",
    "upstream_cooldown": "rate limited by the remote",
    "rate_limited": "rate limited by the remote",
    "timeout": "timed out",
    "error": "the remote answer could not be used",
}


# --------------------------------------------------------------------- window


def _raw_bound(value: object, what: str) -> str | None:
    """A caller's window bound as text (None: open); ValueError for a type that is not a DateLike."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a date, got {value!r}")
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    raise ValueError(f"{what} must be a date, got {type(value).__name__}")


def _bounds(raw_from: str | None, raw_to: str | None) -> tuple[datetime | None, datetime | None]:
    """``(start, end)`` of a window by the rules of ``util.in_window``; ValueError when unusable.

    The lower bound is the start of the period it names, the upper bound the
    end of it, and an upper bound at exactly midnight UTC means that whole day.
    A bound that is present but unreadable, or a window that ends before it
    starts (to the second, as ``dating`` compares), raises ``ValueError``.
    """
    start = end = None
    if raw_from is not None:
        start = parse_date(raw_from)
        if start is None:
            raise ValueError(f"date_from is not a readable date: {raw_from!r}")
    if raw_to is not None:
        end = parse_date(raw_to, end=True)
        if end is None:
            raise ValueError(f"date_to is not a readable date: {raw_to!r}")
        if (end.hour, end.minute, end.second, end.microsecond) == (0, 0, 0, 0):
            end = end_of_day(end)
    if (
        start is not None
        and end is not None
        and start.replace(microsecond=0) > end.replace(microsecond=0)
    ):
        raise ValueError(f"the window ends before it starts: {raw_from!r} to {raw_to!r}")
    return start, end


def _ymd(value: datetime | None) -> str | None:
    return None if value is None else f"{value.year:04d}-{value.month:02d}-{value.day:02d}"


@dataclass(frozen=True)
class Window:
    """The period a question asks about; build it with ``Window.of``.

    ``raw_from`` and ``raw_to`` are the caller's bounds as text (a ``datetime``
    becomes ISO-8601 by ``util.to_iso``, a ``date`` ``YYYY-MM-DD``, a whole
    number its digits; blank or None means an open side). ``start`` is the
    first instant of the period ``raw_from`` names and ``end`` the last second
    of the period ``raw_to`` names; an upper bound at exactly midnight UTC
    means that whole day, as in ``util.in_window``, the store's search and
    ``dating.period_label``, so ``contains``, ``label``, ``ts14`` and
    ``epoch`` all read one window the same way.

    Built directly, the fields must agree with each other (``start`` and
    ``end`` exactly as ``of`` would compute them), else ``ValueError``.
    """

    raw_from: str | None
    raw_to: str | None
    start: datetime | None
    end: datetime | None

    def __post_init__(self) -> None:
        for name in ("raw_from", "raw_to"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"Window.{name} must be None or non-blank text, got {value!r}")
        if (self.start, self.end) != _bounds(self.raw_from, self.raw_to):
            raise ValueError(
                "Window.start and Window.end must be the bounds' periods; use Window.of"
            )

    @classmethod
    def of(cls, date_from: DateLike, date_to: DateLike, *, require: bool = False) -> Window:
        """The window from ``date_from`` to ``date_to`` (each a DateLike; None or blank: open).

        Raises ``ValueError`` when a bound is not a DateLike or is unreadable
        (``2005-13``, a float, Unix seconds), when the window ends before it
        starts, or, with ``require=True``, when both sides are open.
        """
        raw_from = _raw_bound(date_from, "date_from")
        raw_to = _raw_bound(date_to, "date_to")
        if require and raw_from is None and raw_to is None:
            raise ValueError("a window needs at least one bound (date_from or date_to)")
        start, end = _bounds(raw_from, raw_to)
        return cls(raw_from, raw_to, start, end)

    @property
    def is_open(self) -> bool:
        """True when both sides are open (the window covers all time)."""
        return self.start is None and self.end is None

    def contains(self, value: DateLike) -> bool:
        """``util.in_window(value, raw_from, raw_to)``: inclusive, and never True for an unreadable value."""
        return in_window(value, self.raw_from, self.raw_to)

    def label(self, dateline: DateLike, capture_ts: DateLike) -> str:
        """The period label of a page against this window (``dating.period_label``).

        Never raises for the page's own dates: a missing, unreadable or
        impossible dateline or capture gives a weak label (``U``).
        """
        return period_label(dateline, capture_ts, self.raw_from, self.raw_to)

    def ts14(self) -> tuple[str | None, str | None]:
        """``(start, end)`` as 14-digit Wayback timestamps; None for an open side."""
        return (
            None if self.start is None else to_ts14(self.start),
            None if self.end is None else to_ts14(self.end),
        )

    def epoch(self) -> tuple[int | None, int | None]:
        """``(start, end)`` as whole Unix seconds (rounded down); None for an open side."""
        return (
            None if self.start is None else math.floor(self.start.timestamp()),
            None if self.end is None else math.floor(self.end.timestamp()),
        )

    def to_dict(self) -> dict[str, str | None]:
        """``{"from": "YYYY-MM-DD" | None, "to": "YYYY-MM-DD" | None}``: the days of start and end.

        The window ``("2005", "2005")`` echoes as ``{"from": "2005-01-01", "to": "2005-12-31"}``.
        """
        return {"from": _ymd(self.start), "to": _ymd(self.end)}


# ---------------------------------------------------------------- the pipeline


def gate_context(mode: str) -> str:
    """The licence context of a mode: ``"serve_shared"`` or ``"serve_local"``; ValueError otherwise."""
    if mode == "shared":
        return "serve_shared"
    if mode == "local":
        return "serve_local"
    raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")


def hit_key(hit: Hit) -> tuple[str, str | None]:
    """``(page.url, page.capture_ts)``: what the exclusion ledger checks for a hit."""
    return hit.page.url, hit.page.capture_ts


def hit_id_for(page: Page) -> str:
    """The stable id of one capture of one address, as trails and answers cite it.

    ``"h"`` and 16 lower-case base32 characters of the SHA-1 of
    ``url_key(page.url) + "|" + (page.capture_ts or "")``; it matches
    ``^h[a-z2-7]{16}$``. The same URL (in any spelling ``url_key`` merges) and
    capture always give the same id, whichever lane found it; another capture
    gives another id. A ``page`` that is not a ``models.Page`` raises ``ValueError``.
    """
    if not isinstance(page, Page):
        raise ValueError(f"hit_id_for needs a models.Page, got {type(page).__name__}")
    text = url_key(page.url) + "|" + (page.capture_ts or "")
    return "h" + sha1_b32(text.encode("utf-8"))[:16].lower()


def finish_hits(app: App, hits: Iterable[Hit], window: Window, mode: str) -> list[Hit]:
    """The hits fit to show in ``mode``, labelled for ``window``; input order kept.

    In this order:

    1. ``app.exclusions.filter(hits, key=hit_key)``: an excluded hit, and one
       whose URL has no usable host, is dropped;
    2. ``licences.gate(rows, gate_context(mode), app.sources)``: in shared
       mode a hit from a lane or source not served there (Delicious, HN, or
       one that carries Delicious data) is dropped;
    3. each survivor is copied with ``dataclasses.replace``, with ``label``
       from ``window.label(page.dateline, page.capture_ts)``, ``voice`` from
       ``voice.voice_key(page.url)`` ("" when it raises ``ValueError``) and
       ``hit_id`` from ``hit_id_for(page)``.

    The hits passed in are never changed. Idempotent: finishing finished hits
    gives equal hits. Never touches the network and never raises for a hit's
    content (a row the gate cannot read is dropped by the gate). Raises
    ``ValueError`` for a bad mode, a ``window`` that is not a ``Window``, or
    ``hits`` that is not an iterable of ``models.Hit``; the ledger's own
    ``RuntimeError`` (a lost ledger file) propagates, so nothing is shown
    unchecked.
    """
    context = gate_context(mode)
    if not isinstance(window, Window):
        raise ValueError(f"window must be a Window, got {type(window).__name__}")
    if isinstance(hits, str | bytes | Mapping) or not isinstance(hits, Iterable):
        raise ValueError("hits must be an iterable of models.Hit")
    rows = list(hits)
    for row in rows:
        if not isinstance(row, Hit):
            raise ValueError(f"finish_hits takes models.Hit objects, got {type(row).__name__}")
    kept = app.exclusions.filter(rows, key=hit_key)
    kept = licences.gate(kept, context, app.sources)
    finished: list[Hit] = []
    for hit in kept:
        page = hit.page
        try:
            voice = voice_key(page.url)
        except ValueError:
            voice = ""
        finished.append(
            dataclasses.replace(
                hit,
                label=window.label(page.dateline, page.capture_ts),
                voice=voice,
                hit_id=hit_id_for(page),
            )
        )
    return finished


# ------------------------------------------------------------------- lane types


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{what} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{what} must be a finite number >= 0, got {value!r}")
    return number


def _pair(value: object, what: str) -> tuple[object, object]:
    if (
        isinstance(value, str | bytes | Mapping)
        or not isinstance(value, Sequence)
        or len(value) != 2
    ):
        raise ValueError(f"{what} must be a pair, got {value!r}")
    return value[0], value[1]


@dataclass
class LaneResult:
    """What one lane's ``search`` returns: its hits, or why it has none.

    ``status`` is one of ``coverage.LANE_STATUSES``; hits come only with
    ``"searched"``. ``reason`` is fixed, code-written text (never an
    exception's message). ``window`` is the pair of ISO dates the lane
    actually searched, ``(Window.to_dict()["from"], Window.to_dict()["to"])``,
    or None. ``ms`` is left at 0.0 by lanes; the tool that runs a lane times
    it. ``notes`` are ``(kind, text)`` pairs for ``Coverage.note``, and
    ``retry_after_s`` the wait a refusal asked for, if any.

    ``hits``, ``window`` and ``notes`` are copied into a list, a tuple and a
    list of tuples. Raises ``ValueError`` when ``status`` is not a lane
    status, hits come with another status, a hit is not a ``models.Hit``,
    ``ms`` or ``retry_after_s`` is negative or not a finite number,
    ``reason`` is not text, ``window`` is not None or a pair of ISO text or
    None, or a note is not a pair of strings.
    """

    hits: list[Hit]
    status: str
    reason: str = ""
    window: tuple[str | None, str | None] | None = None
    ms: float = 0.0
    notes: list[tuple[str, str]] = field(default_factory=list)
    retry_after_s: float | None = None

    def __post_init__(self) -> None:
        if isinstance(self.hits, str | bytes | Mapping) or not isinstance(self.hits, Iterable):
            raise ValueError("LaneResult.hits must be a list of models.Hit")
        self.hits = list(self.hits)
        for hit in self.hits:
            if not isinstance(hit, Hit):
                raise ValueError(f"LaneResult.hits holds a {type(hit).__name__}, not a models.Hit")
        if not isinstance(self.status, str) or self.status not in LANE_STATUSES:
            raise ValueError(
                f"LaneResult.status must be one of {LANE_STATUSES}, got {self.status!r}"
            )
        if self.hits and self.status != "searched":
            raise ValueError(f"a lane with status {self.status!r} cannot return hits")
        if not isinstance(self.reason, str):
            raise ValueError(f"LaneResult.reason must be text, got {type(self.reason).__name__}")
        self.ms = _number(self.ms, "LaneResult.ms")
        if self.window is not None:
            low, high = _pair(self.window, "LaneResult.window")
            for side in (low, high):
                if side is not None and not isinstance(side, str):
                    raise ValueError(
                        f"LaneResult.window sides must be ISO text or None, got {side!r}"
                    )
            self.window = (low, high)  # type: ignore[assignment]
        if isinstance(self.notes, str | bytes | Mapping) or not isinstance(self.notes, Iterable):
            raise ValueError("LaneResult.notes must be a list of (kind, text) pairs")
        notes: list[tuple[str, str]] = []
        for note in self.notes:
            kind, text = _pair(note, "a LaneResult note")
            if not isinstance(kind, str) or not isinstance(text, str):
                raise ValueError(f"a LaneResult note must be two strings, got {note!r}")
            notes.append((kind, text))
        self.notes = notes
        if self.retry_after_s is not None:
            self.retry_after_s = _number(self.retry_after_s, "LaneResult.retry_after_s")


class Lane(Protocol):
    """What every search lane is (``local``, ``delicious``, ``arquivo``, ``hn``).

    ``name`` is the lane's name in ``LANE_CLASSES`` and in coverage;
    ``source_id`` its id in the licence manifest (equal to ``name`` for all
    four); ``remote`` is True when ``search`` sends requests (through
    ``app.net`` only). A lane is built with the app: ``cls(app)``.

    ``available(app)`` says whether the lane can run now: ``(True, "")`` or
    ``(False, REASON_DISABLED | REASON_NOT_INGESTED | another short reason)``.
    Licence and mode are not its business; ``build`` decides those.

    ``search(query, date_from, date_to, limit)`` returns a ``LaneResult``. It
    raises ``ValueError`` for an empty query (after strip), a query over
    ``MAX_QUERY_CHARS``, a ``limit`` outside 1..``MAX_LANE_LIMIT`` or a bad
    window (``check_search_args`` does all four). Every ``PastsearchError``
    becomes a ``LaneResult`` via ``result_from_exception``: a lane never lets
    one escape, never retries, never opens a request budget and never times
    itself (``ms`` stays 0.0).
    """

    name: str
    source_id: str
    remote: bool

    def __init__(self, app: App) -> None: ...

    def available(self, app: App) -> tuple[bool, str]: ...

    def search(
        self, query: str, date_from: DateLike, date_to: DateLike, limit: int
    ) -> LaneResult: ...


@dataclass(frozen=True)
class LanePlan:
    """One lane in ``build``'s plan: ready to run (with the built ``lane``), or why not.

    ``status`` is one of ``PLAN_STATUSES``; ``lane`` is the built lane when
    the status is ``"ready"`` and None otherwise, else ``ValueError``.
    ``reason`` is "" for a ready lane, else fixed text for coverage.
    """

    name: str
    lane: Lane | None
    status: str
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError(f"LanePlan.name must be a lane name, got {self.name!r}")
        if self.status not in PLAN_STATUSES:
            raise ValueError(f"LanePlan.status must be one of {PLAN_STATUSES}, got {self.status!r}")
        if (self.status == "ready") != (self.lane is not None):
            raise ValueError("LanePlan.lane is the built lane when ready, and None otherwise")
        if not isinstance(self.reason, str):
            raise ValueError(f"LanePlan.reason must be text, got {type(self.reason).__name__}")


def check_search_args(
    query: object, date_from: DateLike, date_to: DateLike, limit: object
) -> tuple[str, Window, int]:
    """The checks every lane's ``search`` makes: ``(query stripped, Window, limit)``.

    Raises ``ValueError`` for a query that is not text, is empty after
    strip, or is over ``MAX_QUERY_CHARS`` characters; a ``limit`` that is not
    a whole number in 1..``MAX_LANE_LIMIT``; or a bad window (``Window.of``).
    """
    if not isinstance(query, str):
        raise ValueError(f"the query must be text, got {type(query).__name__}")
    text = query.strip()
    if not text:
        raise ValueError("the query must not be empty")
    if len(text) > MAX_QUERY_CHARS:
        raise ValueError(f"the query must be at most {MAX_QUERY_CHARS} characters")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LANE_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LANE_LIMIT}, got {limit!r}")
    return text, Window.of(date_from, date_to), int(limit)


# ------------------------------------------------------------------- the plan


def _lane_class(name: str) -> type:
    """The class ``LANE_CLASSES[name]`` names, imported now; ImportError when it cannot be."""
    spec = LANE_CLASSES[name]
    module_name, _, class_name = spec.partition(":")
    module = importlib.import_module(module_name)
    try:
        return getattr(module, class_name)
    except AttributeError:
        raise ImportError(f"lane {name!r}: {module_name} has no class {class_name}") from None


def build(app: App, mode: str, names: Sequence[str] | None = None) -> list[LanePlan]:
    """One ``LanePlan`` per lane, in ``LANE_CLASSES`` order (or in ``names`` order).

    For each lane: build it (``cls(app)``); if
    ``licences.lane_allowed(lane.source_id, mode, app.sources)`` refuses it,
    the plan is ``not_enabled`` with ``REASON_LICENCE``; else, if
    ``lane.available(app)`` is ``(False, why)``, the plan is ``not_ingested``
    when ``why`` is ``REASON_NOT_INGESTED`` and ``not_enabled`` otherwise,
    with ``why`` as its reason; else it is ``ready`` and carries the lane.
    No lane is skipped silently, and nothing is sent anywhere.

    ``names`` picks lanes by name (a name given twice is planned once).
    Raises ``ValueError`` for a bad mode, a ``names`` that is a single string
    or not iterable, or a name not in ``LANE_CLASSES`` (all checked before
    any lane is built). An ``ImportError`` of a registered lane propagates: a
    lane module that is missing or broken is a defect, never hidden.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    registry = LANE_CLASSES
    if names is None:
        wanted = list(registry)
    else:
        if isinstance(names, str | bytes) or not isinstance(names, Iterable):
            raise ValueError("names must be a list of lane names, not a single string")
        wanted = []
        for name in names:
            if not isinstance(name, str) or name not in registry:
                raise ValueError(f"unknown lane {name!r}; expected one of {', '.join(registry)}")
            if name not in wanted:
                wanted.append(name)
    plans: list[LanePlan] = []
    for name in wanted:
        lane = _lane_class(name)(app)
        allowed, _ = licences.lane_allowed(lane.source_id, mode, app.sources)
        if not allowed:
            plans.append(LanePlan(name, None, "not_enabled", REASON_LICENCE))
            continue
        ok, why = lane.available(app)
        if not ok:
            status = "not_ingested" if why == REASON_NOT_INGESTED else "not_enabled"
            plans.append(LanePlan(name, None, status, why))
            continue
        plans.append(LanePlan(name, lane, "ready", ""))
    return plans


def _retry_after(exc: BaseException) -> float | None:
    """The wait an exception asked for (``retry_after_s``, else ``retry_after``), when usable."""
    for attribute in ("retry_after_s", "retry_after"):
        value = getattr(exc, attribute, None)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if math.isfinite(value) and value >= 0:
            return float(value)
    return None


def result_from_exception(exc: BaseException, *, ms: float = 0.0) -> LaneResult:
    """A ``LaneResult`` with no hits for an exception a lane caught.

    The status follows ``envelope.error_kind_of(exc)``: ``offline`` gives
    ``skipped_offline``, ``cap_exceeded`` ``skipped_cap``,
    ``budget_exhausted`` ``skipped_budget``, ``upstream_rate_limited``
    ``upstream_cooldown``, ``rate_limited`` ``rate_limited``, ``timeout``
    ``timeout``, anything else ``error``. The reason is fixed text for the
    status, never the exception's message (it can hold a URL):
    ``"offline"``, ``"per-answer request cap reached"``, ``"daily request
    limit reached"``, ``"rate limited by the remote"``, ``"timed out"``,
    ``"the remote answer could not be used"``. ``retry_after_s`` is the
    exception's ``retry_after_s`` (``BudgetExhausted``) or ``retry_after``
    (``RateLimited``) when it is a finite number >= 0, else None.
    Raises ``ValueError`` when ``exc`` is not an exception or ``ms`` is bad.
    """
    kind = envelope.error_kind_of(exc)
    status = _STATUS_OF_KIND.get(kind, "error")
    return LaneResult([], status, _REASON_OF_STATUS[status], ms=ms, retry_after_s=_retry_after(exc))
