"""The per-request coverage record: what was searched, what was skipped and why.

Every answer pastsearch gives carries a coverage block (design section 2,
invariant 8), and this module writes it. A request makes one ``Coverage``.
Each lane it runs reports through ``Coverage.lane(name)``, or through the
``Coverage.timed(name)`` helper, which also measures the time and turns an
exception from ``pastsearch.net`` into the matching skip. The record also holds
the period asked about, the remote requests used and left undone, the
exclusion ledger's version and freshness, the tool calls made, and short notes
(whom a source speaks for, ``evidence_thin``, the librarian's state).
``Coverage.to_dict`` gives it as plain JSON for the response envelope, and
``render_coverage`` as a short statement for people.

This module must never:

* call a model, or take text from one. Coverage is written only by code, from
  what the request actually did;
* state absence as non-existence. When nothing was found the statement says
  ``ABSENCE_SENTENCE``, and a reason, note, description or version that uses
  the word "exist" in any form ("did not exist", "None existed",
  "non-existent") or says "nobody wrote", "there was no" or "was absent" is
  refused with ``ValueError``. The check is a net for code-written text, not
  a proof that no text says it some other way;
* touch the network or the disk. The record holds the caller's own arguments;
  it goes back to that caller, and this module never stores it.
"""

from __future__ import annotations

import copy
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any

from pastsearch.envelope import error_kind_of, jsonable, retry_after_seconds
from pastsearch.net import (
    ArchiveBusy,
    CapExceeded,
    NetError,
    Offline,
    PastsearchError,
    RateLimited,
)
from pastsearch.util import DateLike, parse_date, to_iso

__all__ = [
    "ABSENCE_SENTENCE",
    "EVIDENCE_THIN",
    "INTERNAL_REASON",
    "LANE_STATUSES",
    "MAX_TEXT_CHARS",
    "NO_OUTCOME_REASON",
    "SKIP_STATUSES",
    "Coverage",
    "LaneEntry",
    "LaneTimer",
    "render_coverage",
]

LANE_STATUSES: tuple[str, ...] = (
    "searched",
    "skipped_offline",
    "skipped_budget",
    "skipped_cap",
    "not_enabled",
    "not_ingested",
    "timeout",
    "error",
    "upstream_cooldown",
    "rate_limited",
)
SKIP_STATUSES: tuple[str, ...] = LANE_STATUSES[1:]

ABSENCE_SENTENCE = (
    "No evidence was found in the sources searched. That is not evidence that none existed."
)
EVIDENCE_THIN = "evidence_thin"
# What render_coverage says in place of ABSENCE_SENTENCE when no lane was searched.
_NO_SOURCE_LINE = "No source was searched."
NO_OUTCOME_REASON = "no outcome was recorded"
INTERNAL_REASON = "internal error"
MAX_TEXT_CHARS = 300

_LANE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,63}")
_KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
# A freshness key with this prefix may hold one level of counts (by_reason, by_origin).
_BREAKDOWN_PREFIX = "by_"
# Wording that states absence as non-existence. Coverage text never needs the
# word "exist" at all ("did not exist", "None existed", "non existent",
# "inexistente", "had no existence"), so any word holding the stem is refused,
# and so are a few other ways of saying nothing was there. This is a net for
# code-written text, not a proof: ABSENCE_SENTENCE is added by render_coverage
# and never passes through it.
_NON_EXISTENCE_RE = re.compile(
    r"exist|\bnobody\s+wrote\b|\bthere\s+(?:was|were)\s+no\b|\b(?:was|were)\s+absent\b",
    re.IGNORECASE,
)

# How each status reads in the statement (English); a reason follows after a colon.
_STATUS_TEXT = {
    "searched": "searched",
    "skipped_offline": "offline",
    "skipped_budget": "daily budget spent",
    "skipped_cap": "request cap reached",
    "not_enabled": "not enabled",
    "not_ingested": "not ingested yet",
    "timeout": "timed out",
    "error": "failed",
    "upstream_cooldown": "cooling down",
    "rate_limited": "rate limited",
}

# The lane status for an error kind (envelope.ERROR_KINDS) raised inside ``timed``.
_STATUS_OF_KIND = {
    "offline": "skipped_offline",
    "cap_exceeded": "skipped_cap",
    "budget_exhausted": "skipped_budget",
    "upstream_rate_limited": "upstream_cooldown",
    "rate_limited": "rate_limited",
    "timeout": "timeout",
}


# ------------------------------------------------------------------ checking


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _refuse_non_existence(text: str, what: str) -> None:
    if _NON_EXISTENCE_RE.search(text):
        raise ValueError(
            f"{what} states absence as non-existence ({text!r}); "
            "say what was not found in the sources searched instead"
        )


def _clean_text(value: object, what: str, *, allow_empty: bool = False) -> str:
    """One line of code-written text: a string, at most MAX_TEXT_CHARS, no non-existence claim."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string, got {type(value).__name__}")
    text = _one_line(value)
    if not text and not allow_empty:
        raise ValueError(f"{what} must not be empty")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"{what} is longer than {MAX_TEXT_CHARS} characters")
    _refuse_non_existence(text, what)
    return text


def _count(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{what} must be a whole number of at least 0, got {value!r}")
    return int(value)


def _millis(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"ms must be a number, got {value!r}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"ms must be finite and at least 0, got {value!r}")
    return round(value)


def _check_status(status: object) -> str:
    if not isinstance(status, str) or status not in SKIP_STATUSES:
        raise ValueError(f"a skip status must be one of {SKIP_STATUSES}, got {status!r}")
    return status


def _date_text(value: DateLike, what: str) -> str | None:
    """A window bound as text: a string as given, a date in ISO form; None or blank is open."""
    if value is None:
        return None
    text: str | None
    if isinstance(value, bool):
        text = None
    elif isinstance(value, datetime):
        text = to_iso(value)
    elif isinstance(value, date):
        text = value.isoformat()
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
    else:
        text = None
    if text is None or parse_date(text) is None:
        raise ValueError(f"{what} is not a readable date: {value!r}")
    return text


def _span(date_from: DateLike, date_to: DateLike) -> dict[str, str | None]:
    low = _date_text(date_from, "date_from")
    high = _date_text(date_to, "date_to")
    if low is not None and high is not None:
        start, end = parse_date(low), parse_date(high, end=True)
        if start is not None and end is not None and start > end:
            raise ValueError(f"the window starts ({low}) after it ends ({high})")
    return {"from": low, "to": high}


def _window_pair(window: object) -> dict[str, str | None]:
    if isinstance(window, str | bytes) or not isinstance(window, Sequence) or len(window) != 2:
        raise ValueError(f"window must be a pair (date_from, date_to), got {window!r}")
    return _span(window[0], window[1])


def _sorted_keys(value: Any) -> Any:
    """The same plain-JSON value with every mapping's keys in sorted order."""
    if isinstance(value, dict):
        return {key: _sorted_keys(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_sorted_keys(item) for item in value]
    return value


def _breakdown(value: Mapping[Any, Any], what: str) -> dict[str, int]:
    """A ``by_*`` freshness value: short lower-case keys to counts, copied with sorted keys."""
    out: dict[str, int] = {}
    for name in sorted(value, key=str):
        if not isinstance(name, str) or not _KIND_RE.fullmatch(name):
            raise ValueError(f"a key of {what} is a short lower-case identifier, got {name!r}")
        out[name] = _count(value[name], f"{what} {name}")
    return out


def _thin_text(n: int) -> str:
    if n == 0:
        return (
            "Evidence is thin: no record found in the sources searched counts as period "
            "evidence (P1, P2 or E)."
        )
    if n == 1:
        return (
            "Evidence is thin: only 1 record found in the sources searched counts as period "
            "evidence (P1, P2 or E)."
        )
    return (
        f"Evidence is thin: only {n} records found in the sources searched count as period "
        "evidence (P1, P2 or E)."
    )


# --------------------------------------------------------------------- lanes


class LaneEntry:
    """One lane's line in the coverage record; get it from ``Coverage.lane``.

    A lane starts with no outcome. ``searched`` adds hits and time; ``skipped``
    sets a skip status and its reason. A skip is never hidden by a later
    ``searched``: a lane that stopped part of the way keeps its latest skip
    status, and the hits counted before or after it stay, so the record shows
    it was only partly searched (``hits`` is None only when no search of the
    lane finished). A lane that never got an outcome is reported as ``error``
    with the reason ``NO_OUTCOME_REASON``. Thread-safe.
    """

    def __init__(self, name: str, lock: threading.RLock | None = None) -> None:
        if not isinstance(name, str) or not _LANE_NAME_RE.fullmatch(name):
            raise ValueError(
                f"a lane name is 1-64 characters of a-z, 0-9, '_', '.' or '-', got {name!r}"
            )
        self.name = name
        self._lock = lock if lock is not None else threading.RLock()
        self._status: str | None = None
        self._reason = ""
        self._hits: int | None = None
        self._ms: int | None = None
        self._window: dict[str, str | None] | None = None
        self._retry_after_s: int | None = None

    def searched(
        self,
        hits: int,
        ms: float | None = None,
        window: Sequence[DateLike] | None = None,
    ) -> None:
        """Record a finished search of this lane: ``hits`` found, ``ms`` taken, ``window`` covered.

        ``hits`` is a whole number of at least 0; ``ms`` None or a finite number
        of at least 0; ``window`` None or a pair ``(date_from, date_to)`` of
        readable dates (None or blank leaves a side open). Hits and time add up
        over calls, and the latest window wins. The status becomes ``searched``
        unless the lane was already skipped. Bad values raise ``ValueError``.
        """
        count = _count(hits, "hits")
        took = _millis(ms)
        span = None if window is None else _window_pair(window)
        with self._lock:
            self._hits = (self._hits or 0) + count
            if took is not None:
                self._ms = (self._ms or 0) + took
            if span is not None:
                self._window = span
            if self._status is None:
                self._status = "searched"

    def skipped(
        self,
        status: str,
        reason: str = "",
        *,
        ms: float | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        """Record that this lane was not searched, or stopped: ``status`` and why.

        ``status`` is any of ``SKIP_STATUSES`` (every lane status but
        ``searched``); ``reason`` is one line of code-written text, at most
        ``MAX_TEXT_CHARS``, that must not state absence as non-existence.
        ``ms`` adds to the lane's time; ``retry_after_s`` (seconds, rounded up)
        says when the lane may be tried again. The latest skip wins. Bad values
        raise ``ValueError``.
        """
        checked = _check_status(status)
        text = _clean_text(reason, "reason", allow_empty=True)
        took = _millis(ms)
        retry = retry_after_seconds(retry_after_s)
        with self._lock:
            self._status = checked
            self._reason = text
            self._retry_after_s = retry
            if took is not None:
                self._ms = (self._ms or 0) + took

    @property
    def status(self) -> str | None:
        """The lane status so far (None until an outcome is recorded)."""
        with self._lock:
            return self._status

    @property
    def hits(self) -> int | None:
        """Hits found so far (None when no search of the lane finished)."""
        with self._lock:
            return self._hits

    @property
    def ms(self) -> int | None:
        """Milliseconds spent so far (None when never measured)."""
        with self._lock:
            return self._ms

    def to_dict(self) -> dict[str, Any]:
        """This lane as plain JSON: status, reason, hits, ms, window, retry_after_s (in that order)."""
        with self._lock:
            status = self._status
            return {
                "status": status if status is not None else "error",
                "reason": self._reason if status is not None else NO_OUTCOME_REASON,
                "hits": self._hits,
                "ms": self._ms,
                "window": None if self._window is None else dict(self._window),
                "retry_after_s": self._retry_after_s,
            }


class LaneTimer:
    """What a ``Coverage.timed`` block reports about its lane.

    Set ``hits`` (and, if the lane covered a known period, ``window``, a pair
    ``(date_from, date_to)``) before the block ends, or call ``skip`` when the
    lane turns out not to be searchable. They are checked when the block ends.
    """

    def __init__(self) -> None:
        self.hits: int = 0
        self.window: Sequence[DateLike] | None = None
        self._skip: tuple[str, str] | None = None

    def skip(self, status: str, reason: str = "") -> None:
        """Mark the lane as not searched (any of ``SKIP_STATUSES``); ``ValueError`` on bad input."""
        self._skip = (_check_status(status), _clean_text(reason, "reason", allow_empty=True))

    @property
    def skipped_as(self) -> tuple[str, str] | None:
        """``(status, reason)`` when the block called ``skip``, else None."""
        return self._skip


def _skip_for(exc: PastsearchError) -> tuple[str, str, int | None]:
    """(status, reason, retry_after_s) for an error pastsearch raised on purpose inside a lane.

    The reasons are fixed text: the exception's own text can hold URLs, paths
    or query text. A class that declares ``error_kind`` opted in to showing its
    text, and that text is used when it passes the checks.
    """
    kind = error_kind_of(exc)
    status = _STATUS_OF_KIND.get(kind, "error")
    if isinstance(exc, RateLimited):
        retry = _lenient_retry(exc.retry_after)
        left = f"; about {retry} s left" if retry is not None else ""
        reason = _reason_or(
            f"{exc.host or 'the source'} asked for a pause{left}",
            f"the source asked for a pause{left}",
        )
        return status, reason, retry
    if isinstance(exc, Offline):
        return status, "nothing was sent", None
    if isinstance(exc, CapExceeded):
        reason = _reason_or(
            f"at most {exc.cap} archive requests per answer", "the request cap was reached"
        )
        return status, reason, None
    if isinstance(exc, NetError):
        if exc.timed_out:
            return status, "no answer within the time limit", None
        if exc.too_large:
            return status, "an answer was over the size limit", None
        return status, "network error", None
    if isinstance(exc, ArchiveBusy):
        return status, "another pastsearch process holds the Archive lane", None
    if kind != "internal":
        try:
            text = _clean_text(str(exc), "reason")
        except ValueError:
            text = kind.replace("_", " ")
        return status, text, _lenient_retry(getattr(exc, "retry_after_s", None))
    return status, INTERNAL_REASON, None


def _keep_partial_hits(entry: LaneEntry, timer: LaneTimer) -> None:
    """Record the hits a ``timed`` block counted before an error stopped it.

    A lane that gathered results page by page keeps them when a later page
    fails, so the record must count them too (the lane then reads "partly
    searched") instead of saying it found nothing. Only a whole number above
    0 counts; a bad window is left out rather than raised from an error path.
    """
    hits = timer.hits
    if isinstance(hits, bool) or not isinstance(hits, int) or hits <= 0:
        return
    try:
        entry.searched(hits, window=timer.window)
    except ValueError:
        entry.searched(hits)


def _reason_or(text: str, fallback: str) -> str:
    """``text`` when it passes the reason checks, else the fixed ``fallback``.

    A reason built from an exception's fields (a host name, a cap) must never
    make the skip itself raise: the upstream condition would be lost and the
    error reported as the caller's fault.
    """
    try:
        return _clean_text(text, "reason")
    except ValueError:
        return fallback


def _lenient_retry(value: object) -> int | None:
    try:
        return retry_after_seconds(value)  # type: ignore[arg-type]
    except ValueError:
        return None


# ------------------------------------------------------------------ Coverage


class Coverage:
    """The coverage record of one request, written only by code. Thread-safe.

    ``clock`` gives seconds (monotonic by default) and is used only by
    ``timed``; tests inject a fake one. Lanes are kept by name; everything
    else is set by the methods below. ``to_dict`` gives the record as plain
    JSON with a stable order, so the same request gives the same bytes.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        if not callable(clock):
            raise ValueError("clock must be a callable that returns seconds")
        self._clock = clock
        self._lock = threading.RLock()
        self._lanes: dict[str, LaneEntry] = {}
        self._calls: list[dict[str, Any]] = []
        self._notes: list[tuple[str, str]] = []
        self._remote: dict[str, Any] | None = None
        self._window: dict[str, str | None] | None = None
        self._exclusions: dict[str, Any] | None = None

    # ------------------------------------------------------------- lanes

    def lane(self, name: str) -> LaneEntry:
        """The entry for lane ``name``, made on first use; the same object every time.

        A lane name is 1-64 characters of ``a-z``, ``0-9``, ``_``, ``.`` or
        ``-``, starting with a letter or digit; anything else raises
        ``ValueError``.
        """
        if not isinstance(name, str) or not _LANE_NAME_RE.fullmatch(name):
            raise ValueError(
                f"a lane name is 1-64 characters of a-z, 0-9, '_', '.' or '-', got {name!r}"
            )
        with self._lock:
            entry = self._lanes.get(name)
            if entry is None:
                entry = self._lanes[name] = LaneEntry(name, self._lock)
            return entry

    def _elapsed_ms(self, started: float) -> int:
        return round(max(0.0, self._clock() - started) * 1000)

    @contextmanager
    def timed(self, name: str) -> Iterator[LaneTimer]:
        """Run one lane's work in a ``with`` block, timed with the injected clock.

        The block gets a ``LaneTimer``: set ``timer.hits`` (and
        ``timer.window``), or call ``timer.skip(status, reason)``. When the
        block ends normally the lane is marked ``searched`` (or skipped, if the
        block said so), with the milliseconds it took.

        When an error pastsearch raises on purpose (``PastsearchError``)
        escapes the block, the lane gets the matching skip and the exception
        is swallowed, so the code after the block runs and whatever the block
        was computing stays None. Hits the block already set on the timer
        (a whole number above 0) are kept, so a lane that gathered results
        before a later page failed reads "partly searched" with them:
        ``Offline`` gives ``skipped_offline``,
        ``CapExceeded`` ``skipped_cap``, ``RateLimited`` ``upstream_cooldown``
        (with ``retry_after_s``), a ``NetError`` that timed out ``timeout``,
        and any other ``pastsearch.net`` error ``error``. Another module's
        exception that declares an ``error_kind`` maps by that kind
        (``budget_exhausted`` gives ``skipped_budget``, ``rate_limited``
        ``rate_limited``), else ``error``. Any other exception (a bug, a
        ``ValueError`` for the caller's bad input) marks the lane ``error``
        with the reason ``INTERNAL_REASON`` and is raised again; an interrupt
        such as ``KeyboardInterrupt`` passes through untouched. An exception's
        own text never reaches the record, and a reason built from its fields
        (a host name) that fails the text checks becomes fixed text, so the
        skip itself never raises. A bad ``hits``, ``window`` or skip raises
        ``ValueError`` when the block ends normally.
        """
        entry = self.lane(name)
        timer = LaneTimer()
        started = self._clock()
        try:
            yield timer
        except PastsearchError as exc:
            status, reason, retry = _skip_for(exc)
            _keep_partial_hits(entry, timer)
            entry.skipped(status, reason, ms=self._elapsed_ms(started), retry_after_s=retry)
            return
        except Exception:
            entry.skipped("error", INTERNAL_REASON, ms=self._elapsed_ms(started))
            raise
        took = self._elapsed_ms(started)
        if timer.skipped_as is not None:
            status, reason = timer.skipped_as
            entry.skipped(status, reason, ms=took)
        else:
            entry.searched(timer.hits, ms=took, window=timer.window)

    # --------------------------------------------------- the rest of it

    def record_call(
        self, tool: str, args: Mapping[str, Any], result_ids: Iterable[str | int]
    ) -> None:
        """Record one tool call this request made: its name, its arguments and the ids it returned.

        ``tool`` is a non-empty one-line string (at most 100 characters);
        ``args`` a mapping of plain JSON values (copied, keys sorted);
        ``result_ids`` a list of strings or whole numbers (not one bare
        string). Calls are kept in the order recorded. The arguments are the
        caller's own and are never rendered. Bad values raise ``ValueError``.
        """
        if (
            not isinstance(tool, str)
            or not tool.strip()
            or len(tool) > 100
            or tool != _one_line(tool)
        ):
            raise ValueError(f"tool must be a non-empty one-line name, got {tool!r}")
        if not isinstance(args, Mapping):
            raise ValueError(f"args must be a mapping, got {type(args).__name__}")
        plain_args = _sorted_keys(jsonable(args))
        if isinstance(result_ids, str | bytes | Mapping) or not isinstance(result_ids, Iterable):
            raise ValueError("result_ids must be a list of ids")
        ids: list[str | int] = []
        for item in result_ids:
            if isinstance(item, bool) or not isinstance(item, str | int):
                raise ValueError(f"each result id must be a string or a whole number, got {item!r}")
            ids.append(str.__str__(item) if isinstance(item, str) else int(item))
        with self._lock:
            self._calls.append({"tool": tool, "args": plain_args, "result_ids": ids})

    def note(self, kind: str, text: str) -> None:
        """Add a short note of a given ``kind`` (``population``, ``librarian``, ``public_build``, ...).

        ``kind`` is 1-40 characters of ``a-z``, ``0-9`` and ``_``, starting
        with a letter; ``text`` one non-empty line of at most
        ``MAX_TEXT_CHARS`` that must not state absence as non-existence. Notes
        keep the order they were added in, and the same note is kept once. Use
        ``thin_evidence`` rather than writing an ``evidence_thin`` note by
        hand. Bad values raise ``ValueError``.
        """
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
            raise ValueError(f"a note kind is a short lower-case identifier, got {kind!r}")
        clean = _clean_text(text, "note text")
        with self._lock:
            if (kind, clean) not in self._notes:
                self._notes.append((kind, clean))

    def thin_evidence(self, n_period_hits: int, threshold: int = 2) -> bool:
        """Note ``evidence_thin`` when fewer than ``threshold`` hits are period evidence.

        ``n_period_hits`` counts the hits labelled P1, P2 or E (a whole number
        of at least 0); ``threshold`` is a whole number of at least 1. Returns
        True when the evidence is thin. The latest call wins: it replaces any
        earlier ``evidence_thin`` note, or removes it when the evidence is no
        longer thin. Bad values raise ``ValueError``.
        """
        n = _count(n_period_hits, "n_period_hits")
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
            raise ValueError(f"threshold must be a whole number of at least 1, got {threshold!r}")
        thin = n < threshold
        with self._lock:
            self._notes = [note for note in self._notes if note[0] != EVIDENCE_THIN]
            if thin:
                self._notes.append((EVIDENCE_THIN, _thin_text(n)))
        return thin

    def remote(self, used: int, left_undone: int | Iterable[str]) -> None:
        """Record the remote requests this answer used and those it left undone.

        ``used`` is a whole number of at least 0. ``left_undone`` is either a
        count, or a list of short code-written descriptions of the requests not
        made (for example a CDX lookup by host), whose length is then the
        count. The latest call wins. Bad values raise ``ValueError``.
        """
        n_used = _count(used, "used")
        undone: list[str] = []
        if isinstance(left_undone, int) and not isinstance(left_undone, bool):
            n_left = _count(left_undone, "left_undone")
        elif isinstance(left_undone, str | bytes | Mapping) or not isinstance(
            left_undone, Iterable
        ):
            raise ValueError("left_undone must be a count or a list of descriptions")
        else:
            undone = [_clean_text(item, "left_undone item") for item in left_undone]
            n_left = len(undone)
        with self._lock:
            self._remote = {"used": n_used, "left_undone": n_left, "undone": undone}

    def window(self, date_from: DateLike, date_to: DateLike) -> None:
        """Record the period the request asked about; None or blank leaves a side open.

        A bound is readable date text (kept as given), a ``date`` (ISO form)
        or a ``datetime`` (``YYYY-MM-DDTHH:MM:SSZ``). An unreadable bound, or a
        window that starts after it ends, raises ``ValueError``. The latest
        call wins.
        """
        span = _span(date_from, date_to)
        with self._lock:
            self._window = span

    def exclusions(self, version: str | int, freshness: str | Mapping[str, Any] | None) -> None:
        """Record the exclusion ledger's version and how fresh it is.

        ``version`` is a non-empty string or a whole number of at least 0.
        ``freshness`` is one line of text, a mapping of short lower-case keys
        (``updated``, ``origin``, ...) to strings, numbers or None (copied with
        sorted keys), or None when unknown. A key starting with ``by_`` may
        instead hold one level of counts (short lower-case keys to whole
        numbers of at least 0), as ``ExclusionLedger.freshness()`` gives
        ``by_reason`` and ``by_origin``, so that call's result goes in as it
        is. Text must not state absence as non-existence. The latest call
        wins. Bad values raise ``ValueError``.
        """
        if isinstance(version, bool):
            raise ValueError("version must be a string or a whole number, not a bool")
        kept_version: str | int
        if isinstance(version, int):
            kept_version = _count(version, "version")
        elif isinstance(version, str):
            kept_version = _clean_text(version, "version")
        else:
            raise ValueError(f"version must be a string or a whole number, got {version!r}")
        kept: str | dict[str, Any] | None
        if freshness is None:
            kept = None
        elif isinstance(freshness, str):
            kept = _clean_text(freshness, "freshness", allow_empty=True) or None
        elif isinstance(freshness, Mapping):
            kept = {}
            for key in sorted(freshness, key=str):
                if not isinstance(key, str) or not _KIND_RE.fullmatch(key):
                    raise ValueError(
                        f"a freshness key is a short lower-case identifier, got {key!r}"
                    )
                value = freshness[key]
                if key.startswith(_BREAKDOWN_PREFIX) and isinstance(value, Mapping):
                    value = _breakdown(value, f"freshness {key}")
                elif isinstance(value, str):
                    value = _clean_text(value, f"freshness {key}")
                elif isinstance(value, float) and not math.isfinite(value):
                    raise ValueError(f"freshness {key} must be finite")
                elif value is not None and not isinstance(value, int | float):
                    raise ValueError(f"freshness {key} must be text, a number or None")
                kept[key] = value
        else:
            raise ValueError(f"freshness must be text, a mapping or None, got {freshness!r}")
        with self._lock:
            self._exclusions = {"version": kept_version, "freshness": kept}

    def to_dict(self) -> dict[str, Any]:
        """The record as plain JSON types, in a stable order; a fresh copy every time.

        Keys, in order: ``lanes`` (by name, sorted; see ``LaneEntry.to_dict``),
        ``hits`` (the sum over lanes), ``window`` ({from, to} or None),
        ``remote`` ({used, left_undone, undone} or None), ``exclusions``
        ({version, freshness} or None), ``evidence_thin`` (bool), ``notes``
        ([{kind, text}]) and ``calls`` ([{tool, args, result_ids}]).
        """
        with self._lock:
            lanes = {name: self._lanes[name].to_dict() for name in sorted(self._lanes)}
            return {
                "lanes": lanes,
                "hits": sum(lane["hits"] or 0 for lane in lanes.values()),
                "window": None if self._window is None else dict(self._window),
                "remote": copy.deepcopy(self._remote),
                "exclusions": copy.deepcopy(self._exclusions),
                "evidence_thin": any(kind == EVIDENCE_THIN for kind, _ in self._notes),
                "notes": [{"kind": kind, "text": text} for kind, text in self._notes],
                "calls": copy.deepcopy(self._calls),
            }


# ------------------------------------------------------------------- render


def _field(data: Mapping[str, Any], key: str, types: type | tuple[type, ...], what: str) -> Any:
    """``data[key]`` when it is None or of ``types`` (a bool is never a number), else ValueError."""
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) and bool not in (types if isinstance(types, tuple) else (types,)):
        raise ValueError(f"{what} has the wrong type: {value!r}")
    if not isinstance(value, types):
        raise ValueError(f"{what} has the wrong type: {value!r}")
    return value


def _read_text(data: Mapping[str, Any], key: str, what: str) -> str:
    value = _field(data, key, str, what)
    if value is None:
        return ""
    text = _one_line(value)
    _refuse_non_existence(text, what)
    return text


def _read_count(data: Mapping[str, Any], key: str, what: str) -> int | None:
    value = _field(data, key, int, what)
    if value is not None and value < 0:
        raise ValueError(f"{what} must not be negative: {value!r}")
    return value


def _read_span(value: object, what: str) -> str | None:
    """'A to B', 'from A on', 'up to B', or None for an open or missing window."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping with 'from' and 'to'")
    low = _read_text(value, "from", f"{what} from")
    high = _read_text(value, "to", f"{what} to")
    if low and high:
        return f"{low} to {high}"
    if low:
        return f"from {low} on"
    if high:
        return f"up to {high}"
    return None


def _hits_text(n: int) -> str:
    return "1 hit" if n == 1 else f"{n} hits"


def _lane_lines(lanes: object) -> tuple[list[str], int, bool]:
    """The 'Searched', 'Partly searched' and 'Not searched' lines, the total of hits, and
    whether any lane was searched at all (fully or partly)."""
    if lanes is None:
        lanes = {}
    if not isinstance(lanes, Mapping):
        raise ValueError("lanes must be a mapping of lane name to lane")
    searched: list[str] = []
    partly: list[str] = []
    not_searched: list[str] = []
    total = 0
    for name in sorted(lanes, key=str):
        lane = lanes[name]
        if not isinstance(name, str) or not _LANE_NAME_RE.fullmatch(name):
            raise ValueError(f"not a lane name: {name!r}")
        if not isinstance(lane, Mapping):
            raise ValueError(f"lane {name} must be a mapping")
        status = lane.get("status")
        if not isinstance(status, str) or status not in LANE_STATUSES:
            raise ValueError(f"lane {name} has an unknown status: {status!r}")
        reason = _read_text(lane, "reason", f"lane {name} reason")
        hits = _read_count(lane, "hits", f"lane {name} hits")
        span = _read_span(lane.get("window"), f"lane {name} window")
        total += hits or 0
        why = f"{_STATUS_TEXT[status]}: {reason}" if reason else _STATUS_TEXT[status]
        if status == "searched":
            searched.append(f"{name} ({_hits_text(hits or 0)}{', ' + span if span else ''})")
        elif hits is not None:
            partly.append(f"{name} ({_hits_text(hits)}, then {why})")
        else:
            not_searched.append(f"{name} ({why})")
    lines: list[str] = []
    if not (searched or partly or not_searched):
        lines.append(_NO_SOURCE_LINE)
    if searched:
        lines.append("Searched: " + "; ".join(searched) + ".")
    if partly:
        lines.append("Partly searched: " + "; ".join(partly) + ".")
    if not_searched:
        lines.append("Not searched: " + "; ".join(not_searched) + ".")
    return lines, total, bool(searched or partly)


def _remote_line(remote: object) -> str | None:
    if remote is None:
        return None
    if not isinstance(remote, Mapping):
        raise ValueError("remote must be a mapping")
    used = _read_count(remote, "used", "remote used") or 0
    left = _read_count(remote, "left_undone", "remote left_undone") or 0
    undone = remote.get("undone") or []
    if not isinstance(undone, list):
        raise ValueError("remote undone must be a list of descriptions")
    descriptions = []
    for item in undone:
        if not isinstance(item, str):
            raise ValueError("remote undone must be a list of descriptions")
        text = _one_line(item)
        _refuse_non_existence(text, "remote undone item")
        descriptions.append(text)
    if not left:
        return f"Remote requests: {used} used, none left undone."
    listed = f" ({'; '.join(descriptions)})" if descriptions else ""
    return f"Remote requests: {used} used, {left} left undone{listed}."


def _breakdown_text(value: Mapping[Any, Any], what: str) -> str:
    """``(observed 1, operator 2)``: the non-zero counts of a ``by_*`` value, or ``(none)``."""
    counts = _breakdown(value, what)
    shown = [f"{name} {count}" for name, count in counts.items() if count]
    return f"({', '.join(shown) or 'none'})"


def _exclusions_line(exclusions: object) -> str | None:
    if exclusions is None:
        return None
    if not isinstance(exclusions, Mapping):
        raise ValueError("exclusions must be a mapping")
    version = exclusions.get("version")
    if isinstance(version, bool) or not isinstance(version, str | int):
        raise ValueError(f"exclusions version must be text or a number: {version!r}")
    freshness = exclusions.get("freshness")
    if freshness is None:
        fresh = "freshness unknown"
    elif isinstance(freshness, str):
        fresh = _one_line(freshness) or "freshness unknown"
        _refuse_non_existence(fresh, "exclusions freshness")
    elif isinstance(freshness, Mapping):
        parts = []
        for key in sorted(freshness, key=str):
            value = freshness[key]
            if isinstance(key, str) and key.startswith(_BREAKDOWN_PREFIX):
                if isinstance(value, Mapping):
                    value = _breakdown_text(value, f"exclusions freshness {key}")
            if isinstance(value, Mapping | list):
                raise ValueError("exclusions freshness must be flat, but for by_* counts")
            text = _one_line(f"{key} {'unknown' if value is None else value}")
            _refuse_non_existence(text, "exclusions freshness")
            parts.append(text)
        fresh = ", ".join(parts) or "freshness unknown"
    else:
        raise ValueError("exclusions freshness must be text, a mapping or None")
    shown_version = _one_line(str(version))
    _refuse_non_existence(shown_version, "exclusions version")
    return f"Exclusion ledger: version {shown_version}, {fresh}."


def _note_lines(notes: object) -> list[str]:
    if notes is None:
        return []
    if not isinstance(notes, list):
        raise ValueError("notes must be a list")
    thin: list[str] = []
    other: list[str] = []
    for note in notes:
        if not isinstance(note, Mapping):
            raise ValueError("each note must be a mapping with kind and text")
        kind = note.get("kind")
        if not isinstance(kind, str):
            raise ValueError("each note must have a kind")
        text = _read_text(note, "text", f"note {kind}")
        if not text:
            raise ValueError(f"note {kind} has no text")
        if kind == EVIDENCE_THIN:
            thin.append(text)
        else:
            other.append(f"Note: {text}")
    return thin + other


def render_coverage(cov: Mapping[str, Any], lang: str = "en") -> str:
    """A short statement of a coverage record (``Coverage.to_dict()``), one sentence per line.

    In order: what was searched (with hits and the window each lane covered),
    what was partly searched and what was not searched, each with its status
    and reason; the period asked about (each lane's own window, shown beside
    it, says what that lane covered); ``ABSENCE_SENTENCE`` when a lane was
    searched and none found anything, or ``No source was searched.`` when no
    lane was searched at all (first, when there were no lanes); the remote
    requests used and left undone; the exclusion ledger's version and
    freshness; then the notes, ``evidence_thin`` first. Lanes are listed by
    name, so the same record always gives the same text. Absence is never
    stated as non-existence: a record whose text (a reason, a note, a window,
    the exclusions version or freshness) uses the word "exist" is refused.
    Only English is written today; any other ``lang`` (a string) falls back
    to English. Anything that is not a coverage record raises ``ValueError``.
    """
    if not isinstance(lang, str):
        raise ValueError(f"lang must be a language code, got {lang!r}")
    if not isinstance(cov, Mapping):
        raise ValueError(f"expected a coverage record (a mapping), got {type(cov).__name__}")
    lines, total, any_searched = _lane_lines(cov.get("lanes"))
    period = _read_span(cov.get("window"), "window")
    lines.append(f"Period asked about: {period or 'any date (no period was set)'}.")
    if not any_searched:
        if _NO_SOURCE_LINE not in lines:
            lines.append(_NO_SOURCE_LINE)
    elif total == 0:
        lines.append(ABSENCE_SENTENCE)
    for line in (_remote_line(cov.get("remote")), _exclusions_line(cov.get("exclusions"))):
        if line is not None:
            lines.append(line)
    lines.extend(_note_lines(cov.get("notes")))
    return "\n".join(lines)
