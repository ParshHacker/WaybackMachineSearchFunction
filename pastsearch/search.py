"""The two search tools: ``search_past`` (every lane, for a period) and ``search`` (the store only).

``search_past`` asks every lane the mode allows (the local store, the Delicious
map, Arquivo.pt, Hacker News) the same question for the same window, in
parallel, each with a time-out. What they find goes through the one pipeline
(``lanes.finish_hits``: the exclusion ledger, the licence gate for the mode,
labels, voices and hit ids), is ranked (``rank.rank``), and comes back with a
coverage record that names every lane, searched or not, and why (DESIGN
invariant 8). In local mode the top hits are also checked on the live web, and
for each page that is gone the Wayback Machine is asked for a copy near the
window.

``search`` reads the local store's full-text index only. It never builds a
remote lane and never sends a request.

Both are tool functions: they open the per-answer budget
(``net.ensure_budget``) around all their work, so one answer never sends more
than ``cfg.per_answer_cap`` requests to the Archive, nested tools included;
they log the URLs they return in the answers log (``Store.answers``), so
trails can lead only to them; and they never raise. Bad input gives a
``bad_request`` envelope and anything unexpected an ``internal`` one, whose
message never holds the exception's text.

In shared mode a hit's snippet is a quote, so it is cut to the quote ceilings
of DESIGN invariant 6 (``cfg.quote_max_words``, ``cfg.quote_max_fraction`` of
the stored page, ``cfg.quotes_per_voice``).

This module must never store or log the query anywhere but ``asks``, never
send a request outside ``app.net``, never fetch the live web in shared mode,
and never return a hit that did not go through ``finish_hits``.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import logging
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pastsearch import envelope, net
from pastsearch import lanes as lanes_core
from pastsearch import rank as rank_module
from pastsearch import timeline as timeline_module
from pastsearch.config import MODES
from pastsearch.coverage import INTERNAL_REASON, Coverage
from pastsearch.dating import PERIOD_EVIDENCE, PERIOD_ORDER
from pastsearch.lanes import LanePlan, LaneResult, Window, finish_hits, result_from_exception
from pastsearch.lanes.local import LocalLane
from pastsearch.models import Hit
from pastsearch.net import Excluded, NotArchived, PastsearchError
from pastsearch.util import DateLike, parse_date, to_ts14, url_key
from pastsearch.voice import voice_kind

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "NOTE_NOTHING_AFTER",
    "NOTE_NOTHING_BEFORE",
    "NOTE_WINDOW_FUTURE",
    "REPLAY_URL",
    "search",
    "search_past",
]

# The fixed texts of two coverage notes (kinds "window_future" and "before_after").
NOTE_WINDOW_FUTURE = (
    "The period asked about runs past today, so the part after today holds nothing yet."
)
NOTE_NOTHING_BEFORE = "No capture from before the pivot date was found."
NOTE_NOTHING_AFTER = "No capture from the pivot date or later was found."

log = logging.getLogger("pastsearch")

MAX_QUERY_CHARS = 500
# The most hits one call returns.
MAX_LIMIT = 100
# What each lane is asked for, at most (search_past asks for 2 * limit).
_MAX_PER_LANE = 100
# A window of at most this many months gets a timeline by month, else by year.
_MONTH_GRAIN_MONTHS = 24
# The Wayback replay link of a capture (wayback.py builds the same: contract 7.2).
REPLAY_URL = "https://web.archive.org/web/{ts}/{url}"

_WORD_RE = re.compile(r"\S+")
_ECHO_CHARS = 1000


# ------------------------------------------------------------------ arguments


def _check_query(query: object) -> str:
    if not isinstance(query, str):
        raise ValueError(f"the query must be text, got {type(query).__name__}")
    text = query.strip()
    if not text:
        raise ValueError("the query must not be empty")
    if len(text) > MAX_QUERY_CHARS:
        raise ValueError(f"the query must be at most {MAX_QUERY_CHARS} characters")
    return text


def _check_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}, got {limit!r}")
    return int(limit)


def _check_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    return mode


def _check_lanes(names: object) -> list[str] | None:
    """The lane names asked for, or None for every lane; ValueError for an unknown name."""
    if names is None:
        return None
    if isinstance(names, str | bytes | Mapping) or not isinstance(names, Iterable):
        raise ValueError("lanes must be a list of lane names, not a single string")
    known = lanes_core.LANE_CLASSES
    checked: list[str] = []
    for name in names:
        if not isinstance(name, str) or name not in known:
            raise ValueError(f"unknown lane {name!r}; expected one of {', '.join(known)}")
        if name not in checked:
            checked.append(name)
    return checked or None


def _echo(value: object) -> Any:
    """A caller's argument as plain JSON for the ``request`` of an error envelope."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:_ECHO_CHARS]
    if isinstance(value, list | tuple):
        return [_echo(item) for item in value[:50]]
    return f"<{type(value).__name__}>"


# ------------------------------------------------------------------- helpers


def _live_check(app: App, url: str) -> dict[str, Any]:
    """``pastsearch.fetch.live_check(app, url)``: one live GET of a dead-page candidate.

    Imported when first called (fetch.py belongs to another engineer). Tests
    replace this function. Returns ``{"url", "status", "alive", "reason"}``;
    raises only ``ValueError`` for a URL it cannot check.
    """
    from pastsearch.fetch import live_check

    return live_check(app, url)


def _replay_url(url: str, timestamp: object) -> str | None:
    """The Wayback replay link of ``url`` at ``timestamp`` (14 digits); None when unreadable."""
    ts = to_ts14(timestamp)  # type: ignore[arg-type]
    return None if ts is None else REPLAY_URL.format(ts=ts, url=url)


def _cut_words(text: str, words: int) -> str:
    """The first ``words`` words of ``text``: an exact prefix, cut after a word, no ellipsis."""
    if words <= 0:
        return ""
    for count, match in enumerate(_WORD_RE.finditer(text), start=1):
        if count == words:
            return text[: match.end()]
    return text


def _word_ceiling(app: App, hit: Hit) -> int:
    """The most words a shared-mode snippet of ``hit`` may have (DESIGN invariant 6).

    ``cfg.quote_max_words``; for a hit with stored text (``extra["page_id"]``)
    also at most ``cfg.quote_max_fraction`` of that text's words, and at least 1.
    """
    cfg = app.cfg
    page_id = hit.extra.get("page_id")
    if isinstance(page_id, bool) or not isinstance(page_id, int):
        return cfg.quote_max_words
    total = len(app.store.get_text(page_id).split())
    return min(cfg.quote_max_words, max(1, math.floor(cfg.quote_max_fraction * total)))


def _snippet_ceiling(app: App, hits: Sequence[Hit]) -> list[Hit]:
    """Shared-mode quotes: each snippet cut to its ceiling, and at most
    ``cfg.quotes_per_voice`` snippets per voice, in rank order (later hits of
    that voice keep their pointer with ``snippet=None``). New hits; the input
    is not changed.
    """
    used: dict[str, int] = {}
    out: list[Hit] = []
    for hit in hits:
        snippet = hit.page.snippet
        if not snippet:
            out.append(hit)
            continue
        voice = rank_module.voice_group(hit)
        if used.get(voice, 0) >= app.cfg.quotes_per_voice:
            cut: str | None = None
        else:
            used[voice] = used.get(voice, 0) + 1
            cut = _cut_words(snippet, _word_ceiling(app, hit)) or None
        out.append(dataclasses.replace(hit, page=dataclasses.replace(hit.page, snippet=cut)))
    return out


def _record_window(cov: Coverage, window: Window) -> None:
    """``cov.window`` with the caller's bounds; their days when Coverage reads the bounds apart."""
    try:
        cov.window(window.raw_from, window.raw_to)
    except ValueError:
        days = window.to_dict()
        cov.window(days["from"], days["to"])


def _note_window_future(app: App, cov: Coverage, window: Window) -> None:
    """Note (kind ``window_future``) that the window ends after this moment of ``app.wall_clock``."""
    now = datetime.fromtimestamp(app.wall_clock(), UTC)
    if window.end is not None and window.end > now:
        cov.note("window_future", NOTE_WINDOW_FUTURE)


def _check_pivot(pivot: DateLike) -> datetime | None:
    """The pivot as a moment (None: no pivot asked for); ``ValueError`` when it cannot be read."""
    if pivot is None or (isinstance(pivot, str) and not pivot.strip()):
        return None
    when = None if isinstance(pivot, bool | float) else parse_date(pivot)
    if when is None:
        raise ValueError("pivot must be a readable date")
    return when


def _note_before_after(cov: Coverage, hits: Sequence[Hit], pivot: datetime) -> None:
    """Note (kind ``before_after``) each side of ``pivot`` on which no returned hit has a capture."""
    before = after = False
    for hit in hits:
        captured = parse_date(hit.page.capture_ts) if hit.page.capture_ts else None
        if captured is None:
            continue
        if captured < pivot:
            before = True
        else:
            after = True
    if not before:
        cov.note("before_after", NOTE_NOTHING_BEFORE)
    if not after:
        cov.note("before_after", NOTE_NOTHING_AFTER)


def _elapsed_ms(app: App, started: float, finished: float | None = None) -> float:
    end = app.clock() if finished is None else finished
    return max(0.0, (end - started) * 1000.0)


def _voices(hits: Sequence[Hit]) -> list[dict[str, Any]]:
    """One summary per voice: ``{"voice", "kind", "hits", "labels"}``; most hits first."""
    found: dict[str, dict[str, Any]] = {}
    for hit in hits:
        key = rank_module.voice_group(hit)
        entry = found.get(key)
        if entry is None:
            try:
                kind = voice_kind(hit.page.url)
            except ValueError:
                kind = "unknown"
            entry = found[key] = {"voice": key, "kind": kind, "hits": 0, "labels": {}}
        entry["hits"] += 1
        entry["labels"][hit.label] = entry["labels"].get(hit.label, 0) + 1
    for entry in found.values():
        entry["labels"] = {
            label: entry["labels"][label] for label in PERIOD_ORDER if label in entry["labels"]
        }
    return sorted(found.values(), key=lambda entry: (-entry["hits"], entry["voice"]))


def _grain(window: Window) -> str:
    """``"month"`` for a window with both bounds and at most 24 months long, else ``"year"``."""
    if window.start is None or window.end is None:
        return "year"
    months = (window.end.year - window.start.year) * 12 + window.end.month - window.start.month
    return "month" if months + 1 <= _MONTH_GRAIN_MONTHS else "year"


def _timeline(cov: Coverage, ranked: Sequence[Hit], window: Window) -> list[dict[str, Any]]:
    """The timeline of the ranked hits; ``[]`` when no hit has a date in the window."""
    try:
        buckets = timeline_module.timeline(
            ranked, window.raw_from, window.raw_to, grain=_grain(window)
        )
    except ValueError:
        cov.note("timeline", "the window is too long for a timeline")
        return []
    if not any(bucket.total for bucket in buckets):
        return []
    return [bucket.to_dict() for bucket in buckets]


def _terms_note(app: App, cov: Coverage, source_id: str) -> None:
    """The note that a remote source's terms of use have not been read yet (contract 3.7)."""
    entry = app.sources.get(source_id)
    if entry is not None and entry.get("terms_checked_on") is None:
        cov.note("terms", f"{entry['name']}: terms of use not yet read by a person")


def _failure(
    exc: BaseException, cov: Coverage | None, request: Mapping[str, Any]
) -> dict[str, Any]:
    """The error envelope for an exception met after the arguments were accepted.

    A plain ``ValueError`` there is a defect, not the caller's input, so it is
    ``internal`` and its text is not shown.
    """
    log.warning("pastsearch: a search failed (%s)", type(exc).__name__)
    if envelope.error_kind_of(exc) == "bad_request":
        exc = RuntimeError("internal")
    return envelope.from_exception(exc, coverage=cov, request=request)


# ---------------------------------------------------------------- the lanes


def _call_lane(
    clock: Callable[[], float], search: Callable[..., object], *args: object
) -> tuple[object, float]:
    """``(search(*args), clock())``: a lane's result and when it came. Exceptions pass through."""
    result = search(*args)
    return result, clock()


def _run_lanes(
    app: App,
    cov: Coverage,
    plans: Sequence[LanePlan],
    query: str,
    window: Window,
    per_lane: int,
) -> dict[str, list[Hit]]:
    """Run the ready lanes in parallel and record every plan in coverage; ``{name: hits}``.

    A plan that is not ready is recorded as skipped with its reason. A lane
    not done within ``lanes.LANE_TIMEOUT_S`` is recorded as ``timeout`` and
    its later result is ignored. A lane that raises ``ValueError`` (this
    module asked it wrongly) re-raises it; any other exception, a result that
    is not a ``LaneResult``, or hits of another lane, mark it ``error``.
    """
    ready: list[LanePlan] = []
    for plan in plans:
        if plan.status == "ready" and plan.lane is not None:
            ready.append(plan)
        else:
            cov.lane(plan.name).skipped(plan.status, plan.reason)
    if not ready:
        return {}

    timeout = lanes_core.LANE_TIMEOUT_S  # read now, so a test can shorten it
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=len(ready), thread_name_prefix="pastsearch-lane"
    )
    submitted: dict[str, float] = {}
    futures: dict[str, concurrent.futures.Future[tuple[object, float]]] = {}
    try:
        for plan in ready:
            submitted[plan.name] = app.clock()
            futures[plan.name] = net.submit_in_context(
                executor,
                _call_lane,
                app.clock,
                plan.lane.search,  # type: ignore[union-attr]
                query,
                window.raw_from,
                window.raw_to,
                per_lane,
            )
        done, _ = concurrent.futures.wait(futures.values(), timeout=timeout)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    found: dict[str, list[Hit]] = {}
    for plan in ready:
        name = plan.name
        lane = plan.lane
        future = futures[name]
        if getattr(lane, "remote", False):
            _terms_note(app, cov, getattr(lane, "source_id", name))
        if future not in done:
            cov.lane(name).skipped("timeout", "timed out", ms=_elapsed_ms(app, submitted[name]))
            continue
        try:
            result, finished = future.result()
        except ValueError:
            raise
        except Exception as exc:
            log.warning("pastsearch: lane %s failed (%s)", name, type(exc).__name__)
            cov.lane(name).skipped("error", INTERNAL_REASON, ms=_elapsed_ms(app, submitted[name]))
            continue
        ms = _elapsed_ms(app, submitted[name], finished)
        if not isinstance(result, LaneResult) or any(hit.lane != name for hit in result.hits):
            log.warning("pastsearch: lane %s returned something that is not its result", name)
            cov.lane(name).skipped("error", INTERNAL_REASON, ms=ms)
            continue
        if result.status == "searched":
            cov.lane(name).searched(len(result.hits), ms=ms, window=result.window)
            found[name] = result.hits
        else:
            cov.lane(name).skipped(
                result.status, result.reason, ms=ms, retry_after_s=result.retry_after_s
            )
        for kind, text in result.notes:
            cov.note(kind, text)
    return found


# --------------------------------------------------------------- dead pages


def _dead_pages(
    app: App, cov: Coverage, hits: Sequence[Hit], window: Window
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Local mode: ``(dead_pages, archived_of_dead, undone)`` for the first hits.

    The first ``cfg.check_dead_limit`` hits whose source is not ``live`` are
    checked on the live web (``_live_check``); each one found gone
    (``alive`` False) is looked up in the Wayback Machine near the window
    (``app.wayback.availability``). A refusal by the network (cap, daily
    budget, a hold, offline, the Archive lock, an unusable answer) stops the
    lookups at once: coverage keeps the copies found before the stop and the
    matching skip, so the ``wayback`` lane shows it was only partly searched;
    ``undone`` counts the dead pages left without a lookup. A URL
    ``_live_check`` refuses is not checked.
    """
    candidates = [hit for hit in hits if hit.page.source != "live"][: app.cfg.check_dead_limit]
    dead: list[dict[str, Any]] = []
    checked = 0
    for hit in candidates:
        try:
            result = _live_check(app, hit.page.url)
        except ValueError:
            continue
        checked += 1
        if result.get("alive") is False:
            dead.append(
                {
                    "url": hit.page.url,
                    "status": result.get("status"),
                    "reason": result.get("reason"),
                }
            )
    cov.lane("live_check").searched(checked)

    archived: list[dict[str, Any]] = []
    undone = 0
    if not dead:
        return dead, archived, undone
    when = window.raw_from or window.raw_to
    for position, page in enumerate(dead):
        try:
            row = app.wayback.availability(page["url"], when)
        except (Excluded, NotArchived):
            continue
        except PastsearchError as exc:
            skip = result_from_exception(exc)
            entry = cov.lane("wayback")
            entry.searched(len(archived))  # what was found before the stop
            entry.skipped(skip.status, skip.reason, retry_after_s=skip.retry_after_s)
            undone = len(dead) - position
            return dead, archived, undone
        if row is None:
            continue
        replay = _replay_url(page["url"], row.timestamp)
        if replay is None:
            continue
        archived.append({"url": page["url"], "capture_ts": row.capture_ts, "replay_url": replay})
    cov.lane("wayback").searched(len(archived))
    return dead, archived, undone


# ------------------------------------------------------------------ the tools


def search_past(
    app: App,
    query: str,
    date_from: DateLike,
    date_to: DateLike,
    limit: int = 30,
    lanes: Sequence[str] | None = None,
    mode: str = "shared",
    *,
    rank_mode: str = "gated",
    pivot: DateLike = None,
) -> dict[str, Any]:
    """Search every lane the mode allows for ``query`` in a window; an envelope, never an exception.

    Arguments: ``query`` non-empty after strip, at most ``MAX_QUERY_CHARS``;
    a window with at least one bound (``Window.of(..., require=True)``);
    ``limit`` 1..100; ``lanes`` None (all) or names from
    ``lanes.LANE_CLASSES``; ``mode`` "shared" or "local"; ``rank_mode``
    one of ``rank.RANK_MODES``. Any of them bad gives a ``bad_request``
    envelope and nothing is recorded or sent.

    Otherwise the query is recorded in ``asks`` (and nowhere else), and inside
    ``net.ensure_budget(cfg.per_answer_cap)``: the plans of ``app.lanes(mode,
    names=lanes)`` are recorded in coverage; the ready lanes run in parallel
    (``net.submit_in_context``), each asked for ``min(100, 2 * limit)`` hits
    and given ``lanes.LANE_TIMEOUT_S``; each lane's hits go through
    ``finish_hits`` and all of them through ``rank.rank``; the first ``limit``
    are returned. In shared mode each snippet is cut to the quote ceilings.
    In local mode the first ``cfg.check_dead_limit`` hits not fetched live
    are checked on the live web, and the Wayback Machine is asked for a copy
    of each dead one near the window. The returned URLs are logged in the
    answers log under ``answer_id``.

    The envelope's ``data`` is ``{"answer_id", "query", "window", "hits",
    "voices", "timeline", "dead_pages", "archived_of_dead"}`` in that order
    (contract 11.2), and its coverage names every lane, the window, the
    exclusion ledger's version and freshness, the remote requests used and
    left undone, ``evidence_thin`` and the lanes' notes. An unexpected
    failure gives an ``internal`` envelope that never shows its text.

    Two coverage notes of this function are read by the evaluation checks.
    A window that ends after this moment of ``app.wall_clock`` adds a
    ``window_future`` note (``NOTE_WINDOW_FUTURE``). ``pivot`` (a DateLike,
    None for none; unreadable gives ``bad_request``) names a moment a
    before-and-after question turns on: for each side of it on which no
    returned hit has a capture, a ``before_after`` note says so
    (``NOTE_NOTHING_BEFORE``, ``NOTE_NOTHING_AFTER``).
    """
    echo = {
        "tool": "search_past",
        "query": _echo(query),
        "window": {"from": _echo(date_from), "to": _echo(date_to)},
        "limit": _echo(limit),
        "lanes": _echo(list(lanes) if isinstance(lanes, list | tuple) else lanes),
        "mode": _echo(mode),
        "rank_mode": _echo(rank_mode),
    }
    try:
        text = _check_query(query)
        count = _check_limit(limit)
        _check_mode(mode)
        if not isinstance(rank_mode, str) or rank_mode not in rank_module.RANK_MODES:
            raise ValueError(
                f"rank_mode must be one of {', '.join(rank_module.RANK_MODES)}, got {rank_mode!r}"
            )
        window = Window.of(date_from, date_to, require=True)
        names = _check_lanes(lanes)
        pivot_at = _check_pivot(pivot)
    except ValueError as exc:
        return envelope.from_exception(envelope.as_bad_request(exc), request=echo)

    request = {
        "tool": "search_past",
        "query": text,
        "window": window.to_dict(),
        "limit": count,
        "lanes": names,
        "mode": mode,
        "rank_mode": rank_mode,
    }
    cov: Coverage | None = None
    try:
        cov = Coverage(clock=app.clock)
        _record_window(cov, window)
        _note_window_future(app, cov, window)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        app.store.asks.record(text, tool="search_past")
        with net.ensure_budget(app.cfg.per_answer_cap) as budget:
            plans = app.lanes(mode, names=names)
            per_lane = min(_MAX_PER_LANE, 2 * count)
            found = _run_lanes(app, cov, plans, text, window, per_lane)
            finished = {name: finish_hits(app, hits, window, mode) for name, hits in found.items()}
            ranked = rank_module.rank(finished, window, rank_mode=rank_mode)
            hits = ranked[:count]
            if mode == "shared":
                hits = _snippet_ceiling(app, hits)
                dead: list[dict[str, Any]] = []
                archived: list[dict[str, Any]] = []
                undone = 0
                cov.lane("live_check").skipped("not_enabled", "local mode only")
            else:
                dead, archived, undone = _dead_pages(app, cov, hits, window)
            answer_id = app.store.answers.put(
                [hit.page.url for hit in hits] + [page["url"] for page in archived],
                hit_ids=[hit.hit_id for hit in hits] + [None] * len(archived),
            )
            data = {
                "answer_id": answer_id,
                "query": text,
                "window": window.to_dict(),
                "hits": [hit.to_dict() for hit in hits],
                "voices": _voices(hits),
                "timeline": _timeline(cov, ranked, window),
                "dead_pages": dead,
                "archived_of_dead": archived,
            }
            cov.thin_evidence(sum(1 for hit in hits if hit.label in PERIOD_EVIDENCE))
            if pivot_at is not None:
                _note_before_after(cov, hits, pivot_at)
            cov.remote(budget.used, undone)
        return envelope.ok(data, coverage=cov, request=request)
    except Exception as exc:
        return _failure(exc, cov, request)


def search(app: App, query: str, limit: int = 20, mode: str = "shared") -> dict[str, Any]:
    """Search the local store only, with no window; an envelope, never an exception.

    Arguments: ``query`` non-empty after strip, at most ``MAX_QUERY_CHARS``;
    ``limit`` 1..100; ``mode`` "shared" or "local". Any of them bad gives a
    ``bad_request`` envelope.

    The hits are ``LocalLane(app).search(query, None, None, limit)`` (never
    ``app.lanes``, so no remote lane is ever built) through
    ``finish_hits`` for an open window, best score first (then ``url_key``),
    one hit per address (the first). In shared mode each snippet is cut to
    the quote ceilings. The returned URLs and hit ids are logged in the
    answers log, so every hit id returned is found again by
    ``answers.url_of``. ``data`` is ``{"answer_id", "query", "hits"}``.
    Nothing is sent anywhere: the budget it opens (``net.ensure_budget``) is
    never spent. An unexpected failure gives an ``internal`` envelope.
    """
    echo = {"tool": "search", "query": _echo(query), "limit": _echo(limit), "mode": _echo(mode)}
    try:
        text = _check_query(query)
        count = _check_limit(limit)
        _check_mode(mode)
    except ValueError as exc:
        return envelope.from_exception(envelope.as_bad_request(exc), request=echo)

    request = {"tool": "search", "query": text, "limit": count, "mode": mode}
    cov: Coverage | None = None
    try:
        cov = Coverage(clock=app.clock)
        cov.exclusions(app.exclusions.version(), app.exclusions.freshness())
        with net.ensure_budget(app.cfg.per_answer_cap):
            started = app.clock()
            result = LocalLane(app).search(text, None, None, count)
            ms = _elapsed_ms(app, started)
            finished = finish_hits(app, result.hits, Window.of(None, None), mode)
            ordered = sorted(
                finished,
                key=lambda hit: (-hit.score, url_key(hit.page.url), hit.page.capture_ts or ""),
            )
            hits: list[Hit] = []
            seen: set[str] = set()
            for hit in ordered:
                key = url_key(hit.page.url) or hit.page.url
                if key not in seen:
                    seen.add(key)
                    hits.append(hit)
            if mode == "shared":
                hits = _snippet_ceiling(app, hits)
            if result.status == "searched":
                cov.lane("local").searched(len(hits), ms=ms, window=result.window)
            else:
                cov.lane("local").skipped(result.status, result.reason, ms=ms)
            answer_id = app.store.answers.put(
                [hit.page.url for hit in hits], hit_ids=[hit.hit_id for hit in hits]
            )
            data = {
                "answer_id": answer_id,
                "query": text,
                "hits": [hit.to_dict() for hit in hits],
            }
        return envelope.ok(data, coverage=cov, request=request)
    except Exception as exc:
        return _failure(exc, cov, request)
