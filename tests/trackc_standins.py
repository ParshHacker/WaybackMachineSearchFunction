"""Stand-ins for the retrieval functions, shared by every Track C test file.

The serving layer reaches retrieval through one object, ``pastsearch.tools.Retrieval``.
``Standins`` implements its twelve fields with the same signatures as the real
functions and with invented data on example.com, example.org and example.net, so
that a test can say exactly what a tool was called with and what came back. A
``Plan`` chooses what the stand-ins return, whether they fail, block or send
requests. The requests they send go through the ``App``'s own ``Net``, like the
real functions do, so the per-answer budget, the daily counters and the mock
transport of ``make_app`` all see them.

Every one of the twelve methods, and the two methods of ``StandinWayback``,
first appends a ``Call`` to ``Standins.calls`` (so ``ensure_budget``,
``window_of``, ``wayback_of``, ``answers_of`` and ``lanes_of`` are in the list
too: filter by name when a test asks about one tool), then waits on
``plan.block`` when one is set, then raises ``plan.fail[<name>]`` when there is
one.

The helpers at the end build an ``App`` over ``tmp_path`` with fake clocks and a
mock transport (``make_app``), a ``KeyStore`` (``make_keystore``) and all of it
together (``make_rig``). Nothing here touches the network, sleeps, or reads a
clock that a test did not pass in.

This module imports ``pastsearch.tools``, modules of the starting commit and
``tests.helpers``, and nothing of another Track C owner.
"""

from __future__ import annotations

import dataclasses
import functools
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from pastsearch import envelope, net, tools, util
from pastsearch.app import App
from pastsearch.config import MODES, Config
from pastsearch.coverage import Coverage, render_coverage
from pastsearch.keys import KeyStore
from pastsearch.models import Hit, Page
from pastsearch.net import PastsearchError
from pastsearch.voice import voice_key
from tests import helpers
from tests.helpers import FakeClock, FakeServer, Responder

__all__ = [
    "AVAILABILITY_URL",
    "CDX_URL",
    "NO_PERIOD_EVIDENCE",
    "OPERATOR_TOKEN",
    "T0",
    "UNLIMITED_PLANS",
    "Call",
    "Plan",
    "Rig",
    "StandinAnswer",
    "StandinAnswers",
    "StandinBucket",
    "StandinBudgetExhausted",
    "StandinCdxRow",
    "StandinExcluded",
    "StandinFetchResult",
    "StandinIssue",
    "StandinLane",
    "StandinLanePlan",
    "StandinNotArchived",
    "StandinQuote",
    "StandinReport",
    "StandinTrail",
    "StandinVersion",
    "StandinWayback",
    "StandinWindow",
    "Standins",
    "default_buckets",
    "default_captures",
    "default_hits",
    "default_trails",
    "default_versions",
    "hit_id_for",
    "issue_token",
    "local_only_hit",
    "make_app",
    "make_keystore",
    "make_rig",
    "open_responder",
    "trap_responder",
]

# ------------------------------------------------------------------ constants

# The operator's token of every test install: 41 invented characters.
OPERATOR_TOKEN = "operator-token-for-tests-" + "x" * 16
# The default plans of make_keystore: no limit at all, so no test is refused by accident.
UNLIMITED_PLANS: dict[str, dict[str, int]] = {
    "anonymous": {"per_minute": 0, "per_day": 0},
    "free": {"per_minute": 0, "per_day": 0},
    "operator": {"per_minute": 0, "per_day": 0},
}
T0 = helpers.T0  # 2026-03-01 12:00:00 UTC
CDX_URL = "https://web.archive.org/cdx/search/cdx"
AVAILABILITY_URL = "https://archive.org/wayback/available"
NO_PERIOD_EVIDENCE = "No period evidence found in what was searched."

_PERIOD_HEADING = "Period evidence"
_LATER_HEADING = "Later copies of period pages (P3)"
_SHARED_TEXT_NOTE = "full text is shown in local mode only"
_STORED_TEXT = "The new zebra crossings went in on Monday."
_BLOCK_WAIT_S = 10.0
_ANSWER_KEYS = (
    "question",
    "window",
    "mode",
    "opening",
    "period",
    "later_copies",
    "notes",
    "coverage",
)
_ZEBRA_URL = "https://www.example.com/zebra-2005.html"


class StandinBudgetExhausted(PastsearchError):
    """A daily limit is spent (``budget_exhausted``, 429), with the seconds to its reset."""

    error_kind = "budget_exhausted"

    def __init__(
        self,
        message: str = "the daily wayback request limit is used up; it resets at 00:00 UTC",
        *,
        name: str = "wayback",
        retry_after_s: float = 43200.0,
    ) -> None:
        super().__init__(message)
        self.name = name
        self.retry_after_s = float(retry_after_s)


class StandinExcluded(PastsearchError):
    """The address is excluded (``excluded``, 451). The message never names the address."""

    error_kind = "excluded"

    def __init__(self, message: str = "that address is excluded from this service") -> None:
        super().__init__(message)


class StandinNotArchived(PastsearchError):
    """No copy was found (``not_found``, 404). Never means that none ever existed."""

    error_kind = "not_found"

    def __init__(self, message: str = "no copy of that address was found") -> None:
        super().__init__(message)


# --------------------------------------------------------------- data classes


def _bound(value: object, what: str) -> str | None:
    """A window bound as text; None for None or blank. ``ValueError`` when it is unreadable."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError(f"{what} is not a readable date")
    text = str(value).strip()
    if util.parse_date(text) is None:
        raise ValueError(f"{what} is not a readable date")
    return text


@dataclass(frozen=True)
class StandinWindow:
    """The period of a question: the caller's two bounds as text (None: an open side)."""

    raw_from: str | None
    raw_to: str | None

    @classmethod
    def of(cls, date_from: Any, date_to: Any, *, require: bool = False) -> StandinWindow:
        """The window of two bounds. ``ValueError`` when a bound is unreadable, when the end is
        before the start, or, with ``require``, when both are None."""
        raw_from = _bound(date_from, "date_from")
        raw_to = _bound(date_to, "date_to")
        if require and raw_from is None and raw_to is None:
            raise ValueError("a window needs at least one bound (date_from or date_to)")
        if raw_from is not None and raw_to is not None:
            start, end = util.parse_date(raw_from), util.parse_date(raw_to, end=True)
            if start is not None and end is not None and start > end:
                raise ValueError("the window ends before it starts")
        return cls(raw_from, raw_to)

    def to_dict(self) -> dict[str, str | None]:
        """``{"from", "to"}``: the first day and the last day of the window, or None."""
        start = None if self.raw_from is None else util.parse_date(self.raw_from)
        end = None if self.raw_to is None else util.parse_date(self.raw_to, end=True)
        return {
            "from": None if start is None else start.date().isoformat(),
            "to": None if end is None else end.date().isoformat(),
        }


@dataclass(frozen=True)
class StandinFetchResult:
    """What ``fetch`` returns: one page, its text (empty in shared mode) and how it was found."""

    page: Page
    text: str
    fetched_via: str
    truncated: bool
    label: str
    notes: list[str]
    page_id: int | None

    def to_dict(self) -> dict[str, Any]:
        """``{"page", "text", "fetched_via", "truncated", "label", "notes", "page_id"}``."""
        return {
            "page": self.page.to_dict(),
            "text": self.text,
            "fetched_via": self.fetched_via,
            "truncated": self.truncated,
            "label": self.label,
            "notes": list(self.notes),
            "page_id": self.page_id,
        }


@dataclass(frozen=True)
class StandinVersion:
    """One distinct payload of an address over time."""

    digest: str | None
    first_ts: str
    last_ts: str
    captures: int
    statuscode: str | None
    length: int | None
    replay_url: str

    def to_dict(self) -> dict[str, Any]:
        """Every field, in order."""
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class StandinCdxRow:
    """One line of a CDX answer."""

    urlkey: str
    timestamp: str
    original: str
    mimetype: str | None
    statuscode: str | None
    digest: str | None
    length: int | None

    @property
    def capture_ts(self) -> str:
        """The capture time as ISO-8601 UTC, from ``timestamp``."""
        return util.to_iso(self.timestamp) or ""

    def to_dict(self) -> dict[str, Any]:
        """The seven CDX fields plus ``capture_ts``."""
        data = dataclasses.asdict(self)
        data["capture_ts"] = self.capture_ts
        return data


@dataclass(frozen=True)
class StandinBucket:
    """One year or month of a timeline."""

    start: str
    counts: dict[str, int]
    total: int

    def to_dict(self) -> dict[str, Any]:
        """``{"start", "total", "counts"}``."""
        return {"start": self.start, "total": self.total, "counts": dict(self.counts)}


@dataclass(frozen=True)
class StandinTrail:
    """One next step from a hit."""

    kind: str
    url: str
    hit_id: str | None
    note: str

    def to_dict(self) -> dict[str, Any]:
        """``{"kind", "url", "hit_id", "note"}``."""
        return {"kind": self.kind, "url": self.url, "hit_id": self.hit_id, "note": self.note}


@dataclass(frozen=True)
class StandinQuote:
    """One citation of an answer (the fifteen fields of the real ``Quote``)."""

    n: int
    hit_id: str
    page_id: int | None
    url: str
    text: str | None
    start: int | None
    end: int | None
    label: str
    voice: str
    voice_basis: str
    dateline: str | None
    capture_ts: str | None
    date_basis: str
    replay_url: str | None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Every field, in declaration order."""
        return dataclasses.asdict(self)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _quote_line(quote: StandinQuote) -> str:
    """One citation as the real answer writes it (``answer_extractive._quote_line``)."""
    voice = quote.voice or "unknown voice"
    dated = (
        f"dated {quote.dateline} ({quote.date_basis})"
        if quote.dateline
        else f"undated ({quote.date_basis})"
    )
    meta = f"({voice}, {dated}, captured {quote.capture_ts or 'unknown'}, {quote.label})"
    link = quote.replay_url or quote.url
    body = f"[{quote.n}] {meta} {link}"
    if quote.text is not None:
        body = f'[{quote.n}] "{_one_line(quote.text)}" {meta} {link}'
    if quote.note:
        body += f" [{_one_line(quote.note)}]"
    return body


def _quote_from(item: object) -> StandinQuote:
    if isinstance(item, StandinQuote):
        return item
    if not isinstance(item, Mapping):
        raise ValueError("a quote must be a mapping")
    try:
        return StandinQuote(**{str(key): value for key, value in item.items()})
    except TypeError:
        raise ValueError("a quote has unknown keys or lacks some") from None


@dataclass(frozen=True)
class StandinAnswer:
    """An extractive answer: the question, its window and mode, the quotes, notes and coverage."""

    question: str
    window: dict[str, str | None]
    mode: str
    opening: str | None
    period: list[StandinQuote]
    later_copies: list[StandinQuote]
    notes: list[str]
    coverage: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """The answer as plain JSON, keys in field order, quotes as dicts of their fields."""
        return {
            "question": self.question,
            "window": dict(self.window),
            "mode": self.mode,
            "opening": self.opening,
            "period": [quote.to_dict() for quote in self.period],
            "later_copies": [quote.to_dict() for quote in self.later_copies],
            "notes": list(self.notes),
            "coverage": envelope.jsonable(self.coverage),
        }

    def render_text(self) -> str:
        """The answer as plain text, in the form of the real ``Answer.render_text``: the opening
        when set, the period heading and one line per quote, the later-copies heading and its
        lines, the notes, and the coverage statement last, with a blank line between blocks."""
        blocks: list[str] = []
        if self.opening is not None:
            blocks.append(self.opening)
        for heading, quotes in (
            (_PERIOD_HEADING, self.period),
            (_LATER_HEADING, self.later_copies),
        ):
            if quotes:
                blocks.append("\n".join([heading, *(_quote_line(quote) for quote in quotes)]))
        if self.notes:
            blocks.append("\n".join(_one_line(note) for note in self.notes))
        blocks.append(render_coverage(self.coverage))
        return "\n\n".join(blocks)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StandinAnswer:
        """The inverse of ``to_dict``. ``ValueError`` when ``data`` is not a mapping, when a key
        of ``to_dict()`` is missing, or when a quote cannot be read."""
        if not isinstance(data, Mapping):
            raise ValueError("an answer must be a mapping")
        missing = [key for key in _ANSWER_KEYS if key not in data]
        if missing:
            raise ValueError(f"an answer lacks {missing}")
        for section in ("period", "later_copies"):
            if isinstance(data[section], str | bytes | Mapping) or not isinstance(
                data[section], Sequence
            ):
                raise ValueError(f"an answer's {section} must be a list of quotes")
        if not isinstance(data["window"], Mapping) or not isinstance(data["coverage"], Mapping):
            raise ValueError("an answer's window and coverage must be mappings")
        return cls(
            question=data["question"],
            window=dict(data["window"]),
            mode=data["mode"],
            opening=data["opening"],
            period=[_quote_from(item) for item in data["period"]],
            later_copies=[_quote_from(item) for item in data["later_copies"]],
            notes=list(data["notes"]),
            coverage=dict(data["coverage"]),
        )


@dataclass(frozen=True)
class StandinIssue:
    """One failed rule of a citation check."""

    rule: str
    n: int | None
    message: str


@dataclass(frozen=True)
class StandinReport:
    """The outcome of a citation check."""

    ok: bool
    errors: list[StandinIssue]
    dropped: list[int]

    def to_dict(self) -> dict[str, Any]:
        """``{"ok", "errors": [{"rule", "n", "message"}], "dropped"}``."""
        return {
            "ok": self.ok,
            "errors": [
                {"rule": issue.rule, "n": issue.n, "message": issue.message}
                for issue in self.errors
            ],
            "dropped": list(self.dropped),
        }


@dataclass(frozen=True)
class StandinLane:
    """A built lane, as far as the serving layer reads it: whether it sends requests."""

    remote: bool


@dataclass(frozen=True)
class StandinLanePlan:
    """One lane's plan: ready with its lane, or why not."""

    name: str
    lane: StandinLane | None
    status: str
    reason: str


# ------------------------------------------------------------------- the data


def hit_id_for(url: str, capture_ts: str | None) -> str:
    """The real formula: ``"h"`` and the first 16 lower-case base32 characters of the SHA-1 of
    ``util.url_key(url) + "|" + (capture_ts or "")``."""
    text = util.url_key(url) + "|" + (capture_ts or "")
    return "h" + util.sha1_b32(text.encode())[:16].lower()


def _hit(page: Page, lane: str, label: str, **fields: Any) -> Hit:
    return Hit(
        page=page,
        lane=lane,
        label=label,
        voice=voice_key(page.url),
        hit_id=hit_id_for(page.url, page.capture_ts),
        **fields,
    )


def default_hits() -> list[Hit]:
    """Three hits, each a ``models.Hit`` with its hit id and voice set.

    1. The zebra page on www.example.com: lane and source "local", captured 2005-06-01, dated
       2005-05-10 by its dateline, label P1, with a replay link and ``extra`` ``{"page_id": 1}``.
    2. A news page on news.example.org: lane and source "arquivo", captured 2005-02-03, dated
       2004-11-20, label E, ``extra`` ``{}``.
    3. A blog page on blog.example.net: lane and source "local", captured 2009-07-01, dated
       2005-08-15, label P3, ``extra`` ``{"page_id": 3}``.
    """
    first = Page(
        url=_ZEBRA_URL,
        host="",
        title="Zebra crossings on our street",
        snippet="The new zebra crossings went in on Monday and the school traffic changed at once.",
        source="local",
        capture_ts="2005-06-01T00:00:00Z",
        dateline="2005-05-10",
        date_basis="dateline",
        replay_url=f"https://web.archive.org/web/20050601000000/{_ZEBRA_URL}",
    )
    second = Page(
        url="https://news.example.org/2004/crossings.html",
        host="",
        snippet="Council plans more zebra crossings near the market.",
        source="arquivo",
        capture_ts="2005-02-03T10:00:00Z",
        dateline="2004-11-20",
        date_basis="dateline",
    )
    third = Page(
        url="https://blog.example.net/2005/walk.html",
        host="",
        snippet="Walking to work over the zebra crossing every morning.",
        source="local",
        capture_ts="2009-07-01T00:00:00Z",
        dateline="2005-08-15",
        date_basis="dateline",
    )
    return [
        _hit(first, "local", "P1", extra={"page_id": 1}),
        _hit(second, "arquivo", "E", extra={}),
        _hit(third, "local", "P3", extra={"page_id": 3}),
    ]


def local_only_hit() -> Hit:
    """A hit shared mode must never show: a bookmarked page on bookmarks.example.net, lane
    "delicious", source "local", bookmark evidence of 3 people on 2005-04-01, label U."""
    page = Page(url="https://bookmarks.example.net/zebra", host="", source="local", n_users=3)
    return _hit(
        page,
        "delicious",
        "U",
        evidence_basis="bookmark",
        evidence_count=3,
        evidence_date="2005-04-01",
    )


def default_versions() -> list[StandinVersion]:
    """Two versions of the zebra page: three captures in 2005, then one in 2006."""
    return [
        StandinVersion(
            "A" * 32,
            "20050601000000",
            "20050901000000",
            3,
            "200",
            2048,
            f"https://web.archive.org/web/20050601000000/{_ZEBRA_URL}",
        ),
        StandinVersion(
            "B" * 32,
            "20060101000000",
            "20060101000000",
            1,
            "200",
            2210,
            f"https://web.archive.org/web/20060101000000/{_ZEBRA_URL}",
        ),
    ]


def default_captures() -> list[StandinCdxRow]:
    """Three CDX rows on www.example.com, each text/html, status 200, 1500 bytes."""
    rows = (
        ("com,example)/zebra-2005.html", "20050601000000", _ZEBRA_URL),
        ("com,example)/crossings.html", "20050702000000", "https://www.example.com/crossings.html"),
        ("com,example)/", "20050803000000", "https://www.example.com/"),
    )
    return [
        StandinCdxRow(urlkey, timestamp, original, "text/html", "200", "C" * 32, 1500)
        for urlkey, timestamp, original in rows
    ]


def default_buckets() -> list[StandinBucket]:
    """One bucket, the year 2005, holding one P1, one E and one P3."""
    counts = {"P1": 1, "P2": 0, "E": 1, "P3": 1, "B": 0, "L": 0, "U": 0}
    return [StandinBucket("2005", counts, 3)]


def default_trails() -> list[StandinTrail]:
    """One trail: an outlink to the third default hit."""
    third = default_hits()[2]
    return [StandinTrail("outlink", third.page.url, third.hit_id, "linked from the page")]


# ------------------------------------------------------------------- the plan


@dataclass
class Plan:
    """What the stand-ins return and do. Change it before or between calls."""

    hits: list[Hit] = field(default_factory=default_hits)
    # Returned in local mode only.
    local_only_hits: list[Hit] = field(default_factory=lambda: [local_only_hit()])
    # True: local_only_hits are returned in shared mode too (the leak tests).
    leak: bool = False
    versions: list[StandinVersion] = field(default_factory=default_versions)
    captures: list[StandinCdxRow] = field(default_factory=default_captures)
    buckets: list[StandinBucket] = field(default_factory=default_buckets)
    trails: list[StandinTrail] = field(default_factory=default_trails)
    report_ok: bool = True
    # None: the default plans, by mode.
    lanes: list[StandinLanePlan] | None = None
    # Method name ("fetch", "wayback.history", ...) to the exception it raises.
    fail: dict[str, BaseException] = field(default_factory=dict)
    # Every call waits on it (at most 10 s, then RuntimeError).
    block: threading.Event | None = None
    # Extra Archive requests each fetch sends.
    archive_requests: int = 0
    # Live requests search_past makes in local mode.
    dead_checks: int = 1
    # Send the requests the real functions would send.
    network: bool = True


class Call(NamedTuple):
    """One recorded call of a stand-in: its name, the arguments as passed, and the thread."""

    name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    thread: str


def _recorded(name: str, *, envelope_on_failure: bool = False) -> Callable[..., Any]:
    """Record the call under ``name``, wait on the plan's block and apply the plan's failure.

    The wrapper keeps the wrapped method's signature (``inspect.signature`` follows it) and
    records the arguments exactly as they were passed, positional and keyword. With
    ``envelope_on_failure`` a planned failure comes back as its error envelope (the two search
    tools never raise).
    """

    def decorate(method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            standins: Standins = getattr(self, "_standins", self)
            planned = standins._begin(name, args, kwargs)
            if planned is not None:
                if envelope_on_failure and isinstance(planned, Exception):
                    return envelope.from_exception(planned)
                raise planned
            return method(self, *args, **kwargs)

        return wrapper

    return decorate


def _check_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    return mode


class StandinAnswers:
    """The answer log ``search_past`` and ``search`` write: answer id to its hit ids and URLs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answers: dict[str, dict[str, str]] = {}

    def put(self, answer_id: str, hits: Sequence[Hit]) -> None:
        """Log the URLs and hit ids one answer returned."""
        with self._lock:
            self._answers[answer_id] = {hit.hit_id: hit.page.url for hit in hits}

    def known(self, answer_id: str) -> bool:
        """True when that answer id was logged."""
        with self._lock:
            return answer_id in self._answers

    def url_of(self, answer_id: str, hit_id: str) -> str | None:
        """The URL logged with ``hit_id`` in that answer, or None."""
        with self._lock:
            return self._answers.get(answer_id, {}).get(hit_id)


class StandinWayback:
    """What ``wayback_of`` returns. Its calls are recorded in the same ``Standins.calls``, as
    ``"wayback.history"`` and ``"wayback.host_captures"``."""

    def __init__(self, standins: Standins, app: App) -> None:
        self._standins = standins
        self._app = app

    @_recorded("wayback.history")
    def history(
        self, url: str, date_from: Any = None, date_to: Any = None, limit: int = 200
    ) -> list[StandinVersion]:
        """The plan's versions, at most ``limit``; one CDX request when the plan has a network."""
        plan = self._standins.plan
        if plan.network:
            self._app.net.get(CDX_URL, params=[("url", url), ("output", "json")], kind="cdx")  # type: ignore[arg-type]
        return list(plan.versions[:limit])

    @_recorded("wayback.host_captures")
    def host_captures(
        self, host: str, date_from: Any, date_to: Any, max_pages: int = 500, *, worker: bool = False
    ) -> list[StandinCdxRow]:
        """The plan's captures, at most ``max_pages``; one CDX request when the plan has a
        network. ``ValueError`` for a host with a scheme, a path or a space, or no bound."""
        if not isinstance(host, str) or not host or any(mark in host for mark in ("/", ":", " ")):
            raise ValueError("host must be a bare host name, such as www.example.com")
        if date_from is None and date_to is None:
            raise ValueError("a window needs at least one bound (date_from or date_to)")
        plan = self._standins.plan
        if plan.network:
            self._app.net.get(
                CDX_URL,
                params=[("url", f"http://{host}/"), ("matchType", "host")],  # type: ignore[arg-type]
                kind="cdx",
            )
        return list(plan.captures[:max_pages])


class Standins:
    """The twelve fields of ``tools.Retrieval`` over a ``Plan``, recording every call."""

    def __init__(self, plan: Plan | None = None) -> None:
        self.plan: Plan = plan if plan is not None else Plan()
        self.calls: list[Call] = []
        self._lock = threading.Lock()
        self._counter = 0
        self._answers = StandinAnswers()

    # ------------------------------------------------------------ plumbing

    def _begin(
        self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> BaseException | None:
        """Record one call and wait on the block; the planned failure of ``name``, or None."""
        with self._lock:
            self.calls.append(
                Call(name, tuple(args), dict(kwargs), threading.current_thread().name)
            )
        block = self.plan.block
        if block is not None and not block.wait(_BLOCK_WAIT_S):
            raise RuntimeError("the stand-in was never released")
        planned = self.plan.fail.get(name)
        if planned is None and name.startswith("wayback."):
            planned = self.plan.fail.get(name.removeprefix("wayback."))
        return planned

    def retrieval(self) -> tools.Retrieval:
        """A ``tools.Retrieval`` whose twelve fields are this object's methods."""
        return tools.Retrieval(
            search_past=self.search_past,
            search=self.search,
            fetch=self.fetch,
            timeline=self.timeline,
            trails=self.trails,
            extractive_answer=self.extractive_answer,
            validate=self.validate,
            ensure_budget=self.ensure_budget,
            wayback_of=self.wayback_of,
            answers_of=self.answers_of,
            lanes_of=self.lanes_of,
            window_of=self.window_of,
        )

    def names(self) -> list[str]:
        """The name of every recorded call, in order."""
        with self._lock:
            return [call.name for call in self.calls]

    def _plans(self, mode: str) -> list[StandinLanePlan]:
        if self.plan.lanes is not None:
            return list(self.plan.lanes)
        if mode == "local":
            delicious = StandinLanePlan("delicious", StandinLane(False), "ready", "")
        else:
            delicious = StandinLanePlan(
                "delicious", None, "not_enabled", "not served in shared mode (licence)"
            )
        return [
            StandinLanePlan("local", StandinLane(False), "ready", ""),
            delicious,
            StandinLanePlan("arquivo", StandinLane(True), "ready", ""),
            StandinLanePlan("hn", None, "not_ingested", "no data ingested yet"),
        ]

    def _hits(self, mode: str, limit: int) -> list[Hit]:
        hits = list(self.plan.hits)
        if mode == "local" or self.plan.leak:
            hits += list(self.plan.local_only_hits)
        return hits[:limit]

    def _answer_id(self, query: str, hits: Sequence[Hit]) -> str:
        with self._lock:
            self._counter += 1
            counter = self._counter
        answer_id = "a" + util.sha1_b32(f"{counter}|{query}".encode())[:26].lower()
        self._answers.put(answer_id, hits)
        return answer_id

    @staticmethod
    def _voices(hits: Sequence[Hit]) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for hit in hits:
            entry = found.setdefault(
                hit.voice, {"voice": hit.voice, "kind": "unknown", "hits": 0, "labels": {}}
            )
            entry["hits"] += 1
            entry["labels"][hit.label] = entry["labels"].get(hit.label, 0) + 1
        return list(found.values())

    # ------------------------------------------------------------ the tools

    @_recorded("search_past", envelope_on_failure=True)
    def search_past(
        self,
        app: App,
        query: str,
        date_from: Any,
        date_to: Any,
        limit: int = 30,
        lanes: Sequence[str] | None = None,
        mode: str = "shared",
        *,
        rank_mode: str = "gated",
    ) -> dict[str, Any]:
        """An envelope with the plan's hits, never an exception. The question is recorded in
        the store's asks, as the real function does. In local mode, with a network, the first
        ``plan.dead_checks`` hits are asked for on the live web."""
        try:
            if not isinstance(query, str) or not query.strip():
                raise ValueError("the query must not be empty")
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise ValueError("limit must be a whole number from 1 to 100")
            _check_mode(mode)
            window = StandinWindow.of(date_from, date_to, require=True)
        except ValueError as exc:
            return envelope.from_exception(exc)
        text = query.strip()
        app.store.asks.record(text, tool="search_past")
        hits = self._hits(mode, limit)
        answer_id = self._answer_id(text, hits)
        cov = Coverage(clock=app.clock)
        cov.window(window.raw_from, window.raw_to)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        for plan in self._plans(mode):
            if plan.status == "ready":
                cov.lane(plan.name).searched(sum(1 for hit in hits if hit.lane == plan.name))
            else:
                cov.lane(plan.name).skipped(plan.status, plan.reason)
        if mode == "shared":
            cov.lane("live_check").skipped("not_enabled", "local mode only")
        elif self.plan.network:
            checked = 0
            for hit in hits[: self.plan.dead_checks]:
                checked += 1
                try:
                    app.net.get(hit.page.url, kind="live")
                except PastsearchError:
                    continue
            cov.lane("live_check").searched(checked)
        data = {
            "answer_id": answer_id,
            "query": text,
            "window": window.to_dict(),
            "hits": [hit.to_dict() for hit in hits],
            "voices": self._voices(hits),
            "timeline": [bucket.to_dict() for bucket in self.plan.buckets],
            "dead_pages": [],
            "archived_of_dead": [],
        }
        request = {
            "tool": "search_past",
            "query": text,
            "window": window.to_dict(),
            "limit": limit,
            "lanes": None if lanes is None else list(lanes),
            "mode": mode,
            "rank_mode": rank_mode,
        }
        return envelope.ok(data, coverage=cov, request=request)

    @_recorded("search", envelope_on_failure=True)
    def search(self, app: App, query: str, limit: int = 20, mode: str = "shared") -> dict[str, Any]:
        """An envelope with the same hits and no window, never an exception. No request."""
        try:
            if not isinstance(query, str) or not query.strip():
                raise ValueError("the query must not be empty")
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise ValueError("limit must be a whole number from 1 to 100")
            _check_mode(mode)
        except ValueError as exc:
            return envelope.from_exception(exc)
        text = query.strip()
        hits = self._hits(mode, limit)
        cov = Coverage(clock=app.clock)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        cov.lane("local").searched(len(hits))
        data = {
            "answer_id": self._answer_id(text, hits),
            "query": text,
            "hits": [hit.to_dict() for hit in hits],
        }
        request = {"tool": "search", "query": text, "limit": limit, "mode": mode}
        return envelope.ok(data, coverage=cov, request=request)

    @_recorded("fetch")
    def fetch(
        self,
        app: App,
        url: str,
        when: Any = None,
        max_chars: int = 20000,
        *,
        question: str | None = None,
        worker: bool = False,
        mode: str = "shared",
        coverage: Coverage | None = None,
    ) -> StandinFetchResult:
        """The zebra page under the address asked for. With a network: in local mode and
        without ``when`` one live request (a failure is noted, not raised), then one
        availability request, then ``plan.archive_requests`` replay requests. ``Net``
        exceptions propagate. ``ValueError`` for ``worker=True`` while the worker is off, a bad
        address, ``max_chars`` outside 1..200000 or an unreadable ``when``."""
        _check_mode(mode)
        if worker and not app.cfg.worker_enabled:
            raise ValueError("worker=True is for the frontier worker, which is turned off")
        if (
            not isinstance(url, str)
            or not url.lower().startswith(("http://", "https://"))
            or not util.host_of(url)
        ):
            raise ValueError("url must be an http(s) address with a host")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError("max_chars must be a whole number")
        if not 1 <= max_chars <= 200000:
            raise ValueError("max_chars must be from 1 to 200000")
        if when is not None and util.parse_date(when) is None:
            raise ValueError("when is not a readable date")
        notes: list[str] = []
        if self.plan.network:
            if mode == "local" and when is None:
                try:
                    app.net.get(url, kind="live")
                except PastsearchError:
                    notes.append("live: the request failed")
            app.net.get(AVAILABILITY_URL, params=[("url", url)], kind="cdx")  # type: ignore[arg-type]
            for _ in range(self.plan.archive_requests):
                app.net.get(f"https://web.archive.org/web/2005id_/{url}", kind="wayback_page")
        page = dataclasses.replace(
            default_hits()[0].page, url=util.unwrap_archive_url(url), host=""
        )
        if mode == "shared":
            text = ""
            notes.append(_SHARED_TEXT_NOTE)
        else:
            text = _STORED_TEXT[:max_chars]
        if coverage is not None:
            coverage.lane("wayback").searched(1)
        return StandinFetchResult(
            page=page,
            text=text,
            fetched_via="wayback",
            truncated=False,
            label="E" if when is not None else "U",
            notes=notes,
            page_id=1,
        )

    @_recorded("timeline")
    def timeline(
        self,
        hits_or_query: Any,
        date_from: Any,
        date_to: Any,
        grain: str = "year",
        *,
        app: App | None = None,
        mode: str = "shared",
        limit: int = 500,
    ) -> list[StandinBucket]:
        """The plan's buckets. ``ValueError`` for a query string without ``app`` or a grain
        that is not year or month."""
        _check_mode(mode)
        if isinstance(hits_or_query, str) and app is None:
            raise ValueError("a timeline of a query string needs the app (its local store)")
        if grain not in ("year", "month"):
            raise ValueError("grain must be one of year, month")
        return list(self.plan.buckets)

    @_recorded("trails")
    def trails(
        self, app: App, answer_id: str, hit_id: str, *, mode: str = "shared", limit: int = 20
    ) -> list[StandinTrail]:
        """The plan's trails. ``ValueError`` for an answer id that was not logged, or a hit id
        that was not logged with it."""
        _check_mode(mode)
        if not self._answers.known(answer_id):
            raise ValueError("unknown or expired answer id")
        if self._answers.url_of(answer_id, hit_id) is None:
            raise ValueError("that hit is not part of this answer")
        return list(self.plan.trails[:limit])

    @_recorded("extractive_answer")
    def extractive_answer(
        self,
        app: App,
        question: str,
        date_from: Any,
        date_to: Any,
        mode: str = "shared",
        *,
        hits: Sequence[Hit] | None = None,
        limit: int = 30,
    ) -> StandinAnswer:
        """An answer with one quote per hit labelled P1, P2 or E (the hit's snippet) and the P3
        hits as later copies, numbered from 1 across both. ``ValueError`` when both bounds are
        None. No request, and the question is recorded nowhere."""
        _check_mode(mode)
        window = StandinWindow.of(date_from, date_to, require=True)
        period: list[StandinQuote] = []
        later: list[StandinQuote] = []
        candidates = list(hits) if hits is not None else self._hits(mode, limit)
        quoted = [hit for hit in candidates[:limit] if hit.label in ("P1", "P2", "E", "P3")]
        ordered = [hit for hit in quoted if hit.label != "P3"] + [
            hit for hit in quoted if hit.label == "P3"
        ]
        for number, hit in enumerate(ordered, start=1):
            text = hit.page.snippet
            quote = StandinQuote(
                n=number,
                hit_id=hit.hit_id,
                page_id=hit.extra.get("page_id"),
                url=hit.page.url,
                text=text,
                start=None if text is None else 0,
                end=None if text is None else len(text),
                label=hit.label,
                voice=hit.voice,
                voice_basis="voice_key",
                dateline=hit.page.dateline,
                capture_ts=hit.page.capture_ts,
                date_basis=hit.page.date_basis,
                replay_url=hit.page.replay_url,
            )
            (later if hit.label == "P3" else period).append(quote)
        cov = Coverage(clock=app.clock)
        cov.window(window.raw_from, window.raw_to)
        cov.lane("local").searched(len(period) + len(later))
        pages = {quote.url for quote in period}
        return StandinAnswer(
            question=question,
            window=window.to_dict(),
            mode=mode,
            opening=NO_PERIOD_EVIDENCE if len(pages) < 2 else None,
            period=period,
            later_copies=later,
            notes=[],
            coverage=cov.to_dict(),
        )

    @_recorded("validate")
    def validate(self, answer: Any, app: App, mode: str) -> StandinReport:
        """``plan.report_ok`` as a report. ``answer`` is a ``StandinAnswer`` or its dict form;
        any other shape raises ``ValueError``."""
        _check_mode(mode)
        if not isinstance(answer, StandinAnswer):
            StandinAnswer.from_dict(answer)
        if self.plan.report_ok:
            return StandinReport(True, [], [])
        issue = StandinIssue("not_exact", 1, "a quote is not the exact text of its page")
        return StandinReport(False, [issue], [1])

    @_recorded("ensure_budget")
    def ensure_budget(self, cap: int | None = None) -> AbstractContextManager[Any]:
        """``net.answer_budget(cap)``: re-entrant, like the real ``ensure_budget``."""
        return net.answer_budget(cap)

    @_recorded("wayback_of")
    def wayback_of(self, app: App) -> StandinWayback:
        """The stand-in Wayback client of ``app``."""
        return StandinWayback(self, app)

    @_recorded("answers_of")
    def answers_of(self, app: App) -> StandinAnswers:
        """The answer log the two search stand-ins write."""
        return self._answers

    @_recorded("lanes_of")
    def lanes_of(self, app: App, mode: str) -> list[StandinLanePlan]:
        """``plan.lanes``, or the default plans of ``mode``: local ready; delicious ready in
        local mode and not enabled (licence) in shared mode; arquivo ready and remote; hn not
        ingested."""
        return self._plans(_check_mode(mode))

    @_recorded("window_of")
    def window_of(self, date_from: Any, date_to: Any, *, require: bool = False) -> StandinWindow:
        """``StandinWindow.of``."""
        return StandinWindow.of(date_from, date_to, require=require)


# -------------------------------------------------------------------- helpers


def _host_of_request(request: httpx.Request) -> str:
    return (request.url.host or "").lower()


def trap_responder() -> Responder:
    """A responder for ``httpx.MockTransport`` that proves the not-a-proxy rule.

    A request whose host fails ``tools.egress_allowed`` raises
    ``AssertionError("request to a non-archive host")``. Allowed hosts answer: the
    availability path with 200 and no snapshot, the CDX path with 200 and only the header
    row, anything else with 200 and a small HTML page.
    """
    availability = httpx.URL(AVAILABILITY_URL).path
    cdx = httpx.URL(CDX_URL).path
    header = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]

    def respond(request: httpx.Request) -> httpx.Response:
        if not tools.egress_allowed(_host_of_request(request)):
            raise AssertionError("request to a non-archive host")
        if request.url.path == availability:
            return httpx.Response(200, json={"archived_snapshots": {}})
        if request.url.path == cdx:
            return httpx.Response(200, json=[header])
        return httpx.Response(
            200,
            content=b"<html><body>archived</body></html>",
            headers={"content-type": "text/html"},
        )

    return respond


def open_responder() -> Responder:
    """A responder that answers every host with 200 and a small HTML page (the local-mode
    controls, which must be able to reach a page's own host)."""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"<html><body>ok</body></html>", headers={"content-type": "text/html"}
        )

    return respond


def make_app(
    tmp_path: Path,
    *,
    mode: str = "shared",
    respond: Responder | None = None,
    clock: FakeClock | None = None,
    **cfg_overrides: Any,
) -> tuple[App, FakeServer]:
    """An ``App`` under ``tmp_path`` and the ``FakeServer`` every request of its ``Net`` reaches.

    The configuration is ``Config(archive_root=tmp_path / "archive", models_root=tmp_path /
    "models", mode=mode, **cfg_overrides)``; the transport is a ``httpx.MockTransport`` around
    ``FakeServer(clock, respond or trap_responder())``; ``clock`` (a new ``FakeClock`` when
    None) is the monotonic clock, the sleep and the wall clock. The caller closes the app.
    """
    clock = clock if clock is not None else FakeClock()
    server = FakeServer(clock, respond if respond is not None else trap_responder())
    cfg = Config(
        archive_root=tmp_path / "archive",
        models_root=tmp_path / "models",
        mode=mode,
        **cfg_overrides,
    )
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


def make_keystore(
    tmp_path: Path,
    *,
    operator_token: str | None = OPERATOR_TOKEN,
    plans: Mapping[str, Mapping[str, int]] | None = None,
    clock: Callable[[], float] | None = None,
) -> KeyStore:
    """A ``KeyStore`` in ``tmp_path / "keys-test.db"`` that accepts ``tools.route_names()``.

    ``plans`` None means ``UNLIMITED_PLANS``, so that no test is refused by accident; the tests
    of limits pass small plans. ``clock`` None means a new ``FakeClock``.
    """
    return KeyStore(
        tmp_path / "keys-test.db",
        plans if plans is not None else UNLIMITED_PLANS,
        clock=clock if clock is not None else FakeClock(),
        operator_token=operator_token,
        routes=tools.route_names(),
    )


@dataclass
class Rig:
    """An app, its fake server and clock, the stand-ins, a registry, a runner and a key store."""

    app: App
    server: FakeServer
    clock: FakeClock
    standins: Standins
    registry: tools.ToolRegistry
    runner: tools.ToolRunner
    keystore: KeyStore

    def close(self) -> None:
        """Close the runner with its app, then the key store. Safe to call twice."""
        self.runner.close(close_app=True)
        self.keystore.close()


def make_rig(
    tmp_path: Path,
    *,
    mode: str = "shared",
    plan: Plan | None = None,
    respond: Responder | None = None,
    max_queue: int = 32,
    caller_concurrency: int = 32,
    caller_upstream_per_day: int = 0,
    notice: str | None = None,
    examples: Sequence[Mapping[str, str | None]] = (),
    operator_token: str | None = OPERATOR_TOKEN,
    plans: Mapping[str, Mapping[str, int]] | None = None,
    **cfg_overrides: Any,
) -> Rig:
    """``make_app``, ``Standins(plan)``, ``ToolRegistry()``, a ``ToolRunner`` over the
    stand-ins and ``make_keystore``, all on one ``FakeClock``.

    The two per-caller limits are off by default here (32 calls in flight, no daily share),
    like the plans of ``make_keystore``, so that no other test is refused by accident; the
    tests of those limits pass small values. Close the rig in a ``finally`` block.
    """
    clock = FakeClock()
    app, server = make_app(tmp_path, mode=mode, respond=respond, clock=clock, **cfg_overrides)
    try:
        standins = Standins(plan)
        registry = tools.ToolRegistry()
        runner = tools.ToolRunner(
            app,
            registry,
            standins.retrieval(),
            max_queue=max_queue,
            caller_concurrency=caller_concurrency,
            caller_upstream_per_day=caller_upstream_per_day,
            notice=notice,
            examples=examples,
        )
    except BaseException:
        app.close()
        raise
    try:
        keystore = make_keystore(tmp_path, operator_token=operator_token, plans=plans, clock=clock)
    except BaseException:
        runner.close(close_app=True)
        raise
    return Rig(app, server, clock, standins, registry, runner, keystore)


def issue_token(keystore: KeyStore, plan: str = "free") -> str:
    """An issued token for tests: ``keystore.create_token("test caller", plan)``."""
    return keystore.create_token("test caller", plan)
