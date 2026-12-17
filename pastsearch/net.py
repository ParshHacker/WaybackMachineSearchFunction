"""The single choke point for every remote request (brief section 5).

Every lane sends through ``Net.get``, so the manners towards the Internet
Archive and the other public archives hold in one place. There is one HTTP
stack (httpx, here); no other module opens a connection of its own, and
``tests/test_project.py`` checks that.

* one ``httpx.Client`` with the configured time-out (15 s connect and read by
  default), no proxy taken from the environment, and ``User-Agent:
  pastsearch/<version> (+<contact>)`` on every request (with ``; agent model
  <name>`` when ``cfg.agent_model`` is set). ``Net.get`` also keeps an overall
  deadline of the same length for the whole exchange and refuses a body
  larger than ``max_body_bytes``, so a slow or huge answer cannot hold a call
  (rule 6: never hang on the network);
* accounting per request on the wire, not per call: ``Net.get`` follows
  redirects itself, one hop at a time, and every hop is accounted for on its
  own. The kind of a hop comes from where it goes: anything sent to
  ``archive.org`` or a subdomain is a Wayback request (``cdx`` for the shared
  24-a-minute pool of ``CDX_POOL_PATHS``: the CDX, availability and timemap
  APIs and the item search and metadata APIs; ``wayback_page`` for the rest)
  whatever kind the caller named, so a live URL that redirects into the
  Wayback Machine is still capped, paced and held. A redirect from the Archive
  to another host is not followed (``NetError``): a replay must never send a
  request to a third-party host;
* token buckets with even spacing: the cdx pool at ``cdx_per_minute``, Wayback
  page fetches at ``tool_fetch_per_second``, page fetches from the frontier
  worker additionally at ``worker_fetch_per_second``, and requests of kind
  ``other`` to a paced host (``set_host_rate``; Arquivo.pt, HN search and both
  Common Crawl hosts from the configuration) at that host's rate. The buckets
  live on the ``Net`` object, and the application keeps one ``Net`` per
  process, so tools and the worker share them. ``ArchiveLock`` (taken by
  ``App``) keeps a second process from sending to the Archive at the same time;
* the per-answer cap: an ``AnswerBudget`` carried in a ``ContextVar`` that every
  Wayback request spends from (cached results never reach this module, so they
  never count). ``answer_budget`` and ``ensure_budget`` are re-entrant and
  ``submit_in_context`` carries the budget into worker threads, so one tool
  call chain shares one cap. A Wayback request with no budget open is a
  programming error (``RuntimeError``) unless it says why it may go uncapped:
  ``worker=True`` (the frontier worker) or ``uncapped=True`` (net.py only);
* daily limits (``DAILY_NAMES``): an injected ``DailyCounter`` is checked
  before a request and spent at the moment it goes out, for the Archive
  (``wayback``, plus ``ia_items`` for its item APIs) and for each lane host
  (``LANE_HOSTS``). Workers and ``uncapped`` requests are not exempt. A spent
  limit raises ``BudgetExhausted`` and nothing is sent;
* the offline detector (``Uplink``): it flips after ``offline_after_failures``
  consecutive infrastructure failures that involve the Archive or at least two
  different hosts, lets one probe through per ``offline_probe_seconds`` while
  offline, and flips back on the next response. While offline a request fails
  at once with ``Offline``: it never hangs. Failures of the open web (kind
  ``live``) never count, and a live request never takes the probe slot: a dead
  blog is not an outage;
* holds: ``Net.hold`` holds every request to a host (all kinds except
  ``live``). The Archive's own rate-limit answers (a 429, or a 503 carrying
  ``Retry-After``) follow the Archive policy: ``Retry-After`` when it is
  usable, else 15 minutes doubling per further answer up to a day, and the
  third such answer in one UTC day holds until the next UTC midnight. A 429
  from a lane host holds that host for ``Retry-After`` or 15 minutes. Holds
  and the uplink are checked again after the bucket wait, so a request that
  was waiting when a hold began is not sent. Holds (as wall-clock expiry
  times) and the policy's count are saved through an injected ``NetState``,
  so they outlive a restart. Nothing in this module ever retries; the caller
  decides what to do next.

Clocks and sleeps are injectable so the tests never really sleep.
"""

from __future__ import annotations

import contextvars
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, Any, NoReturn, Protocol

import httpx

from pastsearch.config import MAX_LANE_PER_SECOND, MAX_PER_ANSWER_CAP, Config
from pastsearch.util import host_of

__all__ = [
    "ARCHIVE_429_FIRST_HOLD",
    "ARCHIVE_429_STRIKES",
    "ARCHIVE_HOST",
    "CDX_POOL_PATHS",
    "DAILY_NAMES",
    "DEFAULT_PER_ANSWER_CAP",
    "DEFAULT_RETRY_AFTER",
    "IA_ITEM_PATHS",
    "KINDS",
    "LANE_429_HOLD",
    "LANE_HOSTS",
    "MAX_RETRY_AFTER",
    "MIN_RETRY_AFTER",
    "WAYBACK_KINDS",
    "AnswerBudget",
    "ArchiveBusy",
    "ArchiveLock",
    "BudgetExhausted",
    "CapExceeded",
    "DailyCounter",
    "Excluded",
    "Net",
    "NetError",
    "NetState",
    "NotArchived",
    "Offline",
    "PastsearchError",
    "RateLimited",
    "TokenBucket",
    "Uplink",
    "answer_budget",
    "archive_kind",
    "current_budget",
    "daily_names",
    "ensure_budget",
    "lane_of_host",
    "parse_retry_after",
    "submit_in_context",
]

log = logging.getLogger("pastsearch")

KINDS = frozenset({"cdx", "wayback_page", "other", "live"})
WAYBACK_KINDS = frozenset({"cdx", "wayback_page"})
# Kept for compatibility: the hold of after_request(retry_after=<zero or less>)
# and the default of parse_retry_after. Archive answers use the policy below.
DEFAULT_RETRY_AFTER = 60.0
MIN_RETRY_AFTER = 10.0  # a rate limit always means a real pause, whatever the header says
MAX_RETRY_AFTER = 86400.0  # a hold never lasts longer than a day, whatever the header says
DEFAULT_PER_ANSWER_CAP = MAX_PER_ANSWER_CAP
# web.archive.org (CDX, replay) and archive.org (availability) are one service:
# a rate limit from either holds both.
ARCHIVE_HOST = "archive.org"

# The Archive 429 policy (BUILD2_NOTES decision 5): without a usable
# Retry-After the first hold of a UTC day is 15 minutes, doubling with each
# further one up to a day; the third rate-limit answer of a UTC day holds
# until the next UTC midnight.
ARCHIVE_429_FIRST_HOLD = 900.0
ARCHIVE_429_STRIKES = 3
# A 429 from a lane host without a usable Retry-After holds that host this long.
LANE_429_HOLD = 900.0

# Paths on an Archive host that share the 24-a-minute pool with the CDX API
# (BRIEF_CORRECTIONS: CDX and timemap share one pool; BUILD2_NOTES decision 6:
# the item search and metadata APIs too).
CDX_POOL_PATHS: tuple[str, ...] = (
    "/cdx",
    "/wayback/available",
    "/web/timemap",
    "/advancedsearch.php",
    "/services/search/",
    "/metadata/",
)
# The Archive's item search and metadata APIs: they also spend "ia_items".
IA_ITEM_PATHS: tuple[str, ...] = ("/advancedsearch.php", "/services/search/", "/metadata/")

# The other public services, by daily counter name. A host and its subdomains count.
LANE_HOSTS: dict[str, tuple[str, ...]] = {
    "arquivo": ("arquivo.pt",),
    "hn": ("hn.algolia.com",),
    "commoncrawl": ("index.commoncrawl.org", "data.commoncrawl.org"),
}
# Every daily counter a request may spend from.
DAILY_NAMES: tuple[str, ...] = ("wayback", "ia_items", "arquivo", "hn", "commoncrawl")

_DAY_SECONDS = 86400.0

# ---------------------------------------------------------------- exceptions


class PastsearchError(Exception):
    """Base class of every error pastsearch raises on purpose."""


class Offline(PastsearchError):
    """The uplink is down (or presumed down) and no probe is due: nothing was sent."""


class NetError(PastsearchError):
    """A request failed: connection refused, DNS failure, time-out, bad URL, oversized body."""

    def __init__(
        self,
        message: str,
        *,
        url: str | None = None,
        timed_out: bool = False,
        too_large: bool = False,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.timed_out = timed_out
        self.too_large = too_large


class CapExceeded(PastsearchError):
    """The per-answer cap of Wayback requests is spent: nothing was sent."""

    def __init__(self, message: str, *, cap: int = 0, used: int = 0) -> None:
        super().__init__(message)
        self.cap = cap
        self.used = used


class RateLimited(PastsearchError):
    """The remote side asked us to slow down; ``retry_after`` is the wait in seconds."""

    def __init__(self, message: str, *, retry_after: float, host: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.host = host


class ArchiveBusy(PastsearchError):
    """Another process holds the Archive lane (brief §5: one process for all Wayback traffic)."""


class BudgetExhausted(PastsearchError):
    """A daily request limit is used up: nothing was sent.

    ``name`` is the counter (one of ``DAILY_NAMES``) and ``retry_after_s`` the
    seconds until the next 00:00 UTC by the ``Net``'s wall clock, when it
    resets. The message names neither a URL nor a query. Raises
    ``ValueError`` for a name outside ``DAILY_NAMES`` or a ``retry_after_s``
    that is not a finite number of at least 0.
    """

    error_kind = "budget_exhausted"

    def __init__(self, message: str, *, name: str, retry_after_s: float) -> None:
        if name not in DAILY_NAMES:
            raise ValueError(f"unknown daily counter {name!r}; expected one of {DAILY_NAMES}")
        if (
            isinstance(retry_after_s, bool)
            or not isinstance(retry_after_s, int | float)
            or not math.isfinite(retry_after_s)
            or retry_after_s < 0
        ):
            raise ValueError("retry_after_s must be a finite number of seconds, at least 0")
        super().__init__(message)
        self.name = name
        self.retry_after_s = float(retry_after_s)


class Excluded(PastsearchError):
    """The address or capture is excluded from this service (the exclusion ledger).

    The message never names the address: echoing it would hint that it exists.
    """

    error_kind = "excluded"

    def __init__(self, message: str = "that address is excluded from this service") -> None:
        super().__init__(message)


class NotArchived(PastsearchError):
    """No copy of the address was found in the sources asked. Never means "did not exist"."""

    error_kind = "not_found"

    def __init__(self, message: str = "no copy of that address was found") -> None:
        super().__init__(message)


def _budget_exhausted(name: str, wall_now: float) -> BudgetExhausted:
    return BudgetExhausted(
        f"the daily {name} request limit is used up; it resets at 00:00 UTC",
        name=name,
        retry_after_s=_seconds_to_utc_midnight(wall_now),
    )


def _seconds_to_utc_midnight(wall_now: float) -> float:
    """Seconds from ``wall_now`` (Unix seconds) to the next 00:00 UTC; at least 1.0."""
    midnight = (math.floor(wall_now / _DAY_SECONDS) + 1) * _DAY_SECONDS
    return max(1.0, midnight - wall_now)


def _utc_day(wall_now: float) -> str:
    """The UTC day of ``wall_now`` (Unix seconds) as ``YYYY-MM-DD``."""
    return datetime.fromtimestamp(wall_now, UTC).strftime("%Y-%m-%d")


# --------------------------------------------------------------- kinds by host


def _path_of(text: str) -> str:
    try:
        return httpx.URL(text).path
    except (httpx.InvalidURL, ValueError, TypeError):
        return ""


def archive_kind(url: str | httpx.URL | None) -> str | None:
    """``cdx`` or ``wayback_page`` for a request to the Internet Archive; None for any other host.

    ``archive.org`` and every subdomain count. A path starting with one of
    ``CDX_POOL_PATHS`` (the CDX, availability and timemap APIs, the item
    search and metadata APIs) is ``cdx``, the shared 24-a-minute pool;
    everything else there (replays, mementos) is ``wayback_page``.
    """
    if url is None:
        return None
    text = str(url)
    host = host_of(text)
    if not host or not (host == ARCHIVE_HOST or host.endswith("." + ARCHIVE_HOST)):
        return None
    if _path_of(text).startswith(CDX_POOL_PATHS):
        return "cdx"
    return "wayback_page"


def lane_of_host(url_or_host: str | httpx.URL) -> str | None:
    """The ``LANE_HOSTS`` key whose host equals the URL's host or is a parent of it; None otherwise.

    A bare host or a URL may be given; case and a leading ``www.`` do not
    matter. ``notarquivo.pt`` is not ``arquivo.pt``. Raises ``ValueError``
    for anything that is not text or an ``httpx.URL``.
    """
    if not isinstance(url_or_host, str | httpx.URL):
        raise ValueError(f"expected a URL or a host name, got a {type(url_or_host).__name__}")
    host = host_of(str(url_or_host))
    if not host:
        return None
    for lane, hosts in LANE_HOSTS.items():
        for name in hosts:
            if host == name or host.endswith("." + name):
                return lane
    return None


def daily_names(url: str | None, kind: str) -> tuple[str, ...]:
    """The daily counters a request to ``url`` of ``kind`` spends from.

    The Archive (``archive_kind(url)`` is not None, or ``url`` is None and
    ``kind`` is a Wayback kind): ``("wayback",)``, plus ``"ia_items"`` when
    the path starts with one of ``IA_ITEM_PATHS``. A ``LANE_HOSTS`` host (or a
    subdomain) with any kind but ``live``: ``(lane,)``. Anything else,
    including every ``live`` request that does not reach the Archive: ``()``.
    Raises ``ValueError`` for a kind outside ``KINDS``.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown request kind {kind!r}; expected one of {sorted(KINDS)}")
    if archive_kind(url) is not None or (url is None and kind in WAYBACK_KINDS):
        if url is not None and _path_of(str(url)).startswith(IA_ITEM_PATHS):
            return ("wayback", "ia_items")
        return ("wayback",)
    if url is None or kind == "live":
        return ()
    lane = lane_of_host(url)
    return (lane,) if lane is not None else ()


# ---------------------------------------------------- injected daily counter and state


class DailyCounter(Protocol):
    """Daily request counters, one per name in ``DAILY_NAMES`` (``app.StoreDailyCounter``)."""

    def remaining(self, name: str) -> int:
        """Requests left today under ``name``, at least 0; ``ValueError`` for an unknown name."""
        ...

    def spend(self, name: str, n: int = 1) -> None:
        """Count ``n`` requests sent under ``name`` today."""
        ...


class NetState(Protocol):
    """Where a ``Net`` keeps its holds across restarts (``app.StoreNetState``)."""

    def load(self) -> Mapping[str, Any]:
        """The state saved last; ``{}`` when nothing was saved."""
        ...

    def save(self, state: Mapping[str, Any]) -> None:
        """Replace the saved state with ``state`` (plain JSON)."""
        ...


# -------------------------------------------------------------- token bucket


class TokenBucket:
    """A rate limiter with even spacing: one permit every ``1 / rate_per_second`` seconds.

    There is no burst capacity: after an idle spell the next permit is
    immediate, but the one after it still waits a full interval. Each caller
    reserves the next free slot under the lock and then sleeps outside it, so
    concurrent threads get distinct slots, evenly spaced, and never more than
    the rate between them.
    """

    def __init__(
        self,
        rate_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        if not rate_per_second > 0:
            raise ValueError("rate_per_second must be greater than 0")
        self.rate = float(rate_per_second)
        self.interval = 1.0 / self.rate
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_free: float | None = None

    def set_rate(self, rate_per_second: float) -> None:
        """Change the rate; slots already reserved keep their place. ValueError unless > 0."""
        if not rate_per_second > 0:
            raise ValueError("rate_per_second must be greater than 0")
        with self._lock:
            self.rate = float(rate_per_second)
            self.interval = 1.0 / self.rate

    def acquire(self) -> float:
        """Wait for the next permit; return the seconds waited (0.0 when it was free)."""
        with self._lock:
            now = self._clock()
            slot = now if self._next_free is None else max(now, self._next_free)
            self._next_free = slot + self.interval
            wait = slot - now
        if wait > 0:
            self._sleep(wait)
        return wait


# ------------------------------------------------------------------- uplink


class Uplink:
    """The offline detector.

    ``threshold`` consecutive infrastructure failures flip it offline, provided
    they involve the Archive, at least two different hosts, or a request whose
    host is not known: one dead third-party service (a stopped SearXNG, an
    Arquivo.pt outage) is not an uplink outage. The next success flips it back.
    While offline, one probe is let through per ``probe_seconds`` (the first
    one ``probe_seconds`` after the flip). ``probe_due`` only looks;
    ``take_probe`` (also ``allow_attempt``) takes the slot, so a caller can
    take it only once it knows the request will really be sent.
    """

    def __init__(
        self,
        threshold: int = 3,
        probe_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if threshold < 1:
            raise ValueError("threshold must be at least 1")
        if not probe_seconds > 0:
            raise ValueError("probe_seconds must be greater than 0")
        self.threshold = threshold
        self.probe_seconds = float(probe_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._failed_hosts: set[str | None] = set()
        self._offline = False
        self._generation = 0
        self._next_probe = 0.0

    @property
    def offline(self) -> bool:
        with self._lock:
            return self._offline

    @property
    def failures(self) -> int:
        """Consecutive infrastructure failures since the last success."""
        with self._lock:
            return self._failures

    @property
    def generation(self) -> int:
        """How many times the uplink has gone offline so far."""
        with self._lock:
            return self._generation

    def state(self) -> tuple[bool, int, bool]:
        """``(offline, generation, probe due)``, read together."""
        with self._lock:
            due = not self._offline or self._clock() >= self._next_probe
            return self._offline, self._generation, due

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._failed_hosts.clear()
            self._offline = False

    def record_failure(self, host: str | None = None) -> None:
        """Count one infrastructure failure; ``host`` is where it happened (None: unknown)."""
        with self._lock:
            self._failures += 1
            self._failed_hosts.add(host)
            spans_uplink = (
                None in self._failed_hosts
                or ARCHIVE_HOST in self._failed_hosts
                or len(self._failed_hosts) >= 2
            )
            if not self._offline and self._failures >= self.threshold and spans_uplink:
                self._offline = True
                self._generation += 1
                self._next_probe = self._clock() + self.probe_seconds

    def probe_due(self) -> bool:
        """True when a request may be sent now (online, or offline with a probe due). Takes nothing."""
        return self.state()[2]

    def take_probe(self) -> bool:
        """True when a request may be sent now; while offline this takes the probe slot."""
        with self._lock:
            if not self._offline:
                return True
            now = self._clock()
            if now >= self._next_probe:
                self._next_probe = now + self.probe_seconds
                return True
            return False

    def allow_attempt(self) -> bool:
        """The same as ``take_probe`` (kept for callers of the first API)."""
        return self.take_probe()

    def went_offline_since(self, generation: int) -> bool:
        """True when the uplink is offline now and flipped offline after ``generation`` was read."""
        with self._lock:
            return self._offline and self._generation != generation

    def seconds_to_probe(self) -> float:
        """Seconds until the next probe is due (0.0 when online or due now)."""
        with self._lock:
            if not self._offline:
                return 0.0
            return max(0.0, self._next_probe - self._clock())


# ------------------------------------------------------------ answer budget


def _check_cap(cap: object) -> int:
    """``cap`` as a whole number of requests; ValueError unless it is one, at least 0 (not a bool)."""
    if (
        isinstance(cap, bool)
        or not isinstance(cap, int | float)
        or not math.isfinite(cap)
        or cap < 0
        or cap != int(cap)
    ):
        raise ValueError(f"cap must be a whole number of requests, at least 0, got {cap!r}")
    return int(cap)


class AnswerBudget:
    """At most ``cap`` Wayback requests for one answer (one tool call chain). Thread-safe.

    ``cap`` must be a whole number of at least 0, else ``ValueError``.
    """

    def __init__(self, cap: int = DEFAULT_PER_ANSWER_CAP) -> None:
        self.cap = _check_cap(cap)
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.cap - self._used)

    def spend(self) -> None:
        """Take one request from the budget; raise ``CapExceeded`` when none is left."""
        with self._lock:
            if self._used >= self.cap:
                raise CapExceeded(
                    f"per-answer cap of {self.cap} Wayback requests reached",
                    cap=self.cap,
                    used=self._used,
                )
            self._used += 1

    def refund(self) -> None:
        """Give back one request that was spent but, in the end, not sent."""
        with self._lock:
            if self._used > 0:
                self._used -= 1

    def __repr__(self) -> str:
        return f"AnswerBudget(cap={self.cap}, used={self.used})"


_BUDGET: contextvars.ContextVar[AnswerBudget | None] = contextvars.ContextVar(
    "pastsearch_answer_budget", default=None
)


def current_budget() -> AnswerBudget | None:
    """The budget of the call chain running in this context, if one is open."""
    return _BUDGET.get()


@contextmanager
def answer_budget(cap: int | None = None) -> Iterator[AnswerBudget]:
    """Open the per-answer budget for one tool call chain.

    Re-entrant: inside an open budget a nested ``answer_budget`` joins the
    outer one (its own ``cap`` is ignored), so ``search_past`` calling
    ``fetch`` still spends from one cap. ``cap`` None means the default, 6.
    A ``cap`` that is not a whole number of at least 0 raises ``ValueError``,
    nested or not.
    """
    size = DEFAULT_PER_ANSWER_CAP if cap is None else _check_cap(cap)
    outer = _BUDGET.get()
    if outer is not None:
        yield outer
        return
    budget = AnswerBudget(size)
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


@contextmanager
def ensure_budget(cap: int | None = None) -> Iterator[AnswerBudget]:
    """Yield the AnswerBudget already open in this context, else open one with answer_budget(cap).

    A nested call never opens a second budget and never changes the open
    budget's cap, whatever ``cap`` says, so nested tool calls (``search_past``
    calling ``fetch``) share one cap. ``cap`` None means the default, 6.
    ``ValueError`` for a bad cap exactly as ``answer_budget``: a value that is
    not a whole number of at least 0, nested or not. Every tool function
    opens one around all its work; library code never does.
    """
    if cap is not None:
        _check_cap(cap)
    outer = _BUDGET.get()
    if outer is not None:
        yield outer
        return
    with answer_budget(cap) as budget:
        yield budget


def submit_in_context[**P, T](
    executor: Executor, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> Future[T]:
    """``executor.submit`` that runs ``fn`` in a copy of the caller's context.

    The copy holds the same ``AnswerBudget`` object, so worker threads spend
    from the caller's cap.
    """
    ctx = contextvars.copy_context()
    return executor.submit(ctx.run, fn, *args, **kwargs)


# --------------------------------------------------------------- retry-after


def _http_date(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    try:
        when = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _hold_seconds(seconds: float | None, default: float = DEFAULT_RETRY_AFTER) -> float:
    """A rate-limit hold: ``default`` for nothing usable, else clamped to MIN .. MAX."""
    if seconds is None or seconds != seconds or seconds <= 0:  # None, NaN, zero or negative
        return default
    return min(max(float(seconds), MIN_RETRY_AFTER), MAX_RETRY_AFTER)


def parse_retry_after(
    value: str | None,
    default: float = DEFAULT_RETRY_AFTER,
    *,
    now: datetime | None = None,
) -> float:
    """Seconds to hold after a rate limit, from a ``Retry-After`` header.

    The header is delta-seconds or an HTTP date. An HTTP date is measured
    against ``now``, which should be the response's own ``Date`` header, so
    the local clock's skew does not matter (the local clock when None). A
    missing, unreadable, zero or negative value (a date already past) gives
    ``default``; anything else is clamped to ``MIN_RETRY_AFTER`` .. one day. A
    429 always means a real pause.
    """
    if value is None or not value.strip():
        return default
    text = value.strip()
    seconds: float
    try:
        seconds = float(text)
    except ValueError:
        when = _http_date(text)
        if when is None:
            return default
        reference = now if now is not None else datetime.now(UTC)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=UTC)
        seconds = (when - reference).total_seconds()
    return _hold_seconds(seconds, default)


def _usable_retry_after(value: str | None, reference: datetime) -> float | None:
    """The hold a ``Retry-After`` header asks for, clamped to MIN .. MAX; None when it asks nothing.

    None for a missing, blank or unreadable header, and for one that is not a
    finite number of seconds above 0 (an HTTP date already past included):
    the caller then applies its own default, never 60 s. An HTTP date is
    measured against ``reference`` (the response's ``Date`` header, else the
    ``Net``'s wall clock).
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        when = _http_date(text)
        if when is None:
            return None
        seconds = (when - reference).total_seconds()
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(max(seconds, MIN_RETRY_AFTER), MAX_RETRY_AFTER)


def _hold_key(host: str) -> str:
    if host == ARCHIVE_HOST or host.endswith("." + ARCHIVE_HOST):
        return ARCHIVE_HOST
    return host


# -------------------------------------------------------------- archive lock


class ArchiveLock:
    """An exclusive lock on a file: the one process that may send Wayback traffic.

    Brief section 5 asks for one process for all Wayback traffic, with one
    token bucket shared by the tools and the worker. The buckets and holds live
    in one ``Net``, so a second process (a CLI command beside the server, a
    stand-alone worker) would have its own and double the pace. ``App`` gives
    its ``Net`` one of these; the ``Net`` takes it at its first Wayback request
    and keeps it until it closes. ``acquire`` never blocks: it returns False
    while another process holds the lock, and the ``Net`` then raises
    ``ArchiveBusy`` without sending. The operating system releases the lock if
    the process dies.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._handle: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        with self._lock:
            return self._handle is not None

    def acquire(self) -> bool:
        """Take the lock if it is free (True), or say that another process has it (False)."""
        with self._lock:
            if self._handle is not None:
                return True
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path, "a+b")  # held open for as long as the lock is held
            try:
                _lock_file(handle)
            except OSError:
                handle.close()
                return False
            self._handle = handle
            return True

    def release(self) -> None:
        """Give the lock up. Safe to call when it is not held."""
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None:
            try:
                _unlock_file(handle)
            except OSError:
                pass
            handle.close()


def _lock_file(handle: IO[bytes]) -> None:
    """Lock the first byte of an open file without waiting; OSError when it is taken."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------- Net


def _finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


class Net:
    """Every remote request pastsearch makes goes through one of these.

    ``daily`` (a ``DailyCounter``) enforces the daily limits; None means no
    daily limits (unit tests of other rules). ``state`` (a ``NetState``) keeps
    the holds and the Archive 429 count across restarts; None keeps them in
    memory only. ``wall_clock`` (Unix seconds) decides the UTC day and the
    saved expiry times; ``clock`` (monotonic) paces and times everything
    else. Every default keeps the behaviour of a ``Net`` built without them.
    """

    def __init__(
        self,
        cfg: Config,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        *,
        archive_lock: ArchiveLock | None = None,
        daily: DailyCounter | None = None,
        state: NetState | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self.daily = daily
        self._state = state
        self.uplink = Uplink(cfg.offline_after_failures, cfg.offline_probe_seconds, clock)
        self.cdx_bucket = TokenBucket(cfg.cdx_per_minute / 60.0, clock, sleep)
        self.page_bucket = TokenBucket(cfg.tool_fetch_per_second, clock, sleep)
        self.worker_bucket = TokenBucket(cfg.worker_fetch_per_second, clock, sleep)
        self.archive_lock = archive_lock
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()  # one save at a time, in order
        self._daily_lock = threading.Lock()  # the last check and the spend, together
        self._holds: dict[str, float] = {}  # hold key -> expiry on ``clock``
        self._hold_walls: dict[str, float] = {}  # hold key -> expiry on ``wall_clock``
        self._archive_429: dict[str, Any] | None = None  # {"day", "count", "next_default_s"}
        self._wayback_requests = 0
        self._host_groups: dict[str, str] = {}  # paced host -> bucket key
        self._group_buckets: dict[str, TokenBucket] = {}
        # Arquivo.pt, HN and both Common Crawl hosts are paced from the
        # configuration; the two Common Crawl hosts share one bucket.
        for lane, hosts in LANE_HOSTS.items():
            rate = getattr(cfg, f"{lane}_per_second")
            for host in hosts:
                self.set_host_rate(host, rate, group=lane)
        self.client = httpx.Client(
            timeout=httpx.Timeout(cfg.timeout_seconds),
            headers={"User-Agent": cfg.user_agent},
            follow_redirects=True,
            transport=transport,
            # Proxies only by explicit configuration, never from the environment:
            # an inherited ALL_PROXY must not reroute (or break) the Archive traffic.
            trust_env=False,
        )
        self._restore_state()

    # ----------------------------------------------------------- bookkeeping

    @property
    def wayback_requests(self) -> int:
        """Wayback requests (kinds ``cdx`` and ``wayback_page``) let through, in total."""
        with self._lock:
            return self._wayback_requests

    def close(self) -> None:
        try:
            self.client.close()
        finally:
            if self.archive_lock is not None:
                self.archive_lock.release()

    def __enter__(self) -> Net:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def held_for(self, url: str | None = None, kind: str = "cdx") -> float:
        """Seconds left on a hold for this URL's host, any host (0.0 when none).

        ``url`` may be a URL or a bare host; None means the Archive when
        ``kind`` is a Wayback kind. A ``live`` request to a host outside the
        Archive is never held, so it answers 0.0. ``ValueError`` for a kind
        outside ``KINDS``.
        """
        self._check_kind(kind)
        kind = archive_kind(url) or kind
        if kind == "live":
            return 0.0
        key = self._hold_target(kind, url)
        if key is None:
            return 0.0
        with self._lock:
            until = self._holds.get(key)
        if until is None:
            return 0.0
        return max(0.0, until - self._clock())

    def holds(self) -> dict[str, float]:
        """Hold key -> seconds left, for the holds still in force (> 0).

        The key is a host; ``archive.org`` stands for the Archive and every
        subdomain of it.
        """
        now = self._clock()
        with self._lock:
            return {key: until - now for key, until in self._holds.items() if until > now}

    def hold(self, url_or_host: str, seconds: float) -> None:
        """Hold every request (all kinds except "live") to that host for ``seconds``.

        Keyed like the rate-limit holds: ``archive.org`` and all its
        subdomains are one key, any other host is its own key (a leading
        ``www.`` and the case do not matter; subdomains are not covered). An
        existing longer hold is kept. ``seconds`` is capped at
        ``MAX_RETRY_AFTER`` (a day). The hold is saved through ``state`` at
        once, so it outlives a restart. ``ValueError`` for an empty target or
        ``seconds`` that is not a finite number above 0.
        """
        target = host_of(str(url_or_host)) if isinstance(url_or_host, str | httpx.URL) else ""
        if not target:
            raise ValueError("hold: name a host or a URL with a host")
        if not _finite_number(seconds) or seconds <= 0:
            raise ValueError(f"hold: seconds must be a finite number above 0, got {seconds!r}")
        self._apply_hold(_hold_key(target), min(float(seconds), MAX_RETRY_AFTER))

    def set_host_rate(self, host: str, per_second: float, *, group: str | None = None) -> None:
        """Pace kind "other" requests to ``host`` (and its subdomains) through a TokenBucket.

        Hosts given the same ``group`` share one bucket (the last rate given
        for the group applies to all of them). ``ValueError`` for an empty
        host, an empty group, or a rate that is not finite, <= 0 or above
        ``config.MAX_LANE_PER_SECOND`` (5). Calling again replaces the rate.
        Requests of kind ``live`` and Wayback requests are never paced here.
        """
        name = host_of(host) if isinstance(host, str) else ""
        if not name:
            raise ValueError("set_host_rate: host must be a non-empty host name")
        if not _finite_number(per_second) or not 0 < per_second <= MAX_LANE_PER_SECOND:
            raise ValueError(
                f"set_host_rate: per_second must be above 0 and at most "
                f"{MAX_LANE_PER_SECOND:g}, got {per_second!r}"
            )
        if group is not None and (not isinstance(group, str) or not group.strip()):
            raise ValueError("set_host_rate: group must be non-empty text or None")
        key = f"group:{group.strip()}" if group is not None else f"host:{name}"
        with self._lock:
            bucket = self._group_buckets.get(key)
            if bucket is None:
                self._group_buckets[key] = TokenBucket(per_second, self._clock, self._sleep)
            else:
                bucket.set_rate(per_second)
            self._host_groups[name] = key

    def status(self) -> dict[str, Any]:
        """A snapshot for ``health()``.

        ``holds`` is ``holds()``; ``daily`` maps every name in ``DAILY_NAMES``
        to the requests left today when a daily counter is set, else ``{}``.
        """
        now = self._clock()
        with self._lock:
            holds = {k: round(v - now, 1) for k, v in self._holds.items() if v > now}
            sent = self._wayback_requests
        daily = (
            {name: self.daily.remaining(name) for name in DAILY_NAMES}
            if self.daily is not None
            else {}
        )
        return {
            "offline": self.uplink.offline,
            "consecutive_failures": self.uplink.failures,
            "seconds_to_probe": round(self.uplink.seconds_to_probe(), 1),
            "wayback_requests": sent,
            "rate_limit_holds": holds,
            "archive_lock_held": None if self.archive_lock is None else self.archive_lock.held,
            "user_agent": self.cfg.user_agent,
            "holds": self.holds(),
            "daily": daily,
        }

    @staticmethod
    def _check_kind(kind: str) -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown request kind {kind!r}; expected one of {sorted(KINDS)}")

    @staticmethod
    def _hold_target(kind: str, url: str | None) -> str | None:
        if url:
            host = host_of(url)
            return _hold_key(host) if host else None
        return ARCHIVE_HOST if kind in WAYBACK_KINDS else None

    def _host_bucket(self, url: str | None) -> TokenBucket | None:
        """The pacing bucket of the host of ``url`` (or of its nearest paced parent), if any."""
        host = host_of(url) if url else ""
        if not host:
            return None
        labels = host.split(".")
        with self._lock:
            for i in range(len(labels)):
                key = self._host_groups.get(".".join(labels[i:]))
                if key is not None:
                    return self._group_buckets[key]
        return None

    # ----------------------------------------------------------------- holds

    def _apply_hold(self, key: str, seconds: float) -> float:
        """Hold ``key`` for ``seconds`` (a longer hold in force is kept), save, return seconds left."""
        now, wall = self._clock(), self._wall_clock()
        with self._lock:
            current = self._holds.get(key)
            if current is None or now + seconds > current:
                self._holds[key] = now + seconds
                self._hold_walls[key] = wall + seconds
            left = self._holds[key] - now
        self._save_state()
        return left

    def _raise_if_held(self, kind: str, url: str | None) -> None:
        if kind == "live":
            return  # the open web is never held
        target = self._hold_target(kind, url)
        if target is None:
            return
        left = self.held_for(url, kind)
        if left > 0:
            raise RateLimited(
                f"{target} asked us to wait; {left:.0f} s left on the hold",
                retry_after=left,
                host=target,
            )

    # ------------------------------------------------------------ saved state

    def _state_snapshot(self) -> dict[str, Any]:
        """The state to save: holds still in force (wall-clock expiry) and the Archive 429 count."""
        wall = self._wall_clock()
        with self._lock:
            state: dict[str, Any] = {
                "holds": {key: until for key, until in self._hold_walls.items() if until > wall}
            }
            if self._archive_429 is not None:
                state["archive_429"] = dict(self._archive_429)
        return state

    def _save_state(self) -> None:
        """Save through ``state``; a failure is logged, never raised (the hold stays in memory)."""
        if self._state is None:
            return
        with self._state_lock:
            snapshot = self._state_snapshot()
            try:
                self._state.save(snapshot)
            except Exception as exc:
                log.warning(
                    "pastsearch: the rate-limit holds could not be saved (%s); they hold "
                    "until this process ends",
                    type(exc).__name__,
                )

    def _restore_state(self) -> None:
        """Load the saved holds still in force and the Archive 429 count; drop the rest.

        A hold is restored for the seconds left on its wall-clock expiry,
        capped at a day. Expired or unreadable entries are dropped and the
        state is saved again. A state that cannot be loaded is logged and
        treated as empty.
        """
        if self._state is None:
            return
        try:
            saved = self._state.load()
        except Exception as exc:
            log.warning(
                "pastsearch: the saved rate-limit holds could not be read (%s); "
                "starting without them",
                type(exc).__name__,
            )
            return
        if not isinstance(saved, Mapping):
            saved = {"holds": None}  # unreadable: drop it and save a clean state
        changed = set(saved) - {"holds", "archive_429"} != set()
        now, wall = self._clock(), self._wall_clock()
        holds = saved.get("holds", {})
        if not isinstance(holds, Mapping):
            holds, changed = {}, True
        restored: dict[str, tuple[float, float]] = {}
        for key, expiry in holds.items():
            name = _hold_key(host_of(key)) if isinstance(key, str) else ""
            if not name or not _finite_number(expiry) or expiry <= wall:
                changed = True  # unreadable or expired
                continue
            left = min(float(expiry) - wall, MAX_RETRY_AFTER)
            if left < float(expiry) - wall or name != key:
                changed = True
            restored[name] = (now + left, wall + left)
        record = saved.get("archive_429")
        archive_429 = _read_archive_429(record)
        if record is not None and archive_429 != record:
            changed = True
        with self._lock:
            for name, (until, wall_until) in restored.items():
                if until > self._holds.get(name, 0.0):
                    self._holds[name] = until
                    self._hold_walls[name] = wall_until
            self._archive_429 = archive_429
        if changed:
            self._save_state()

    # ------------------------------------------------- the accounting, split

    def _raise_if_daily_spent(self, names: tuple[str, ...]) -> None:
        if self.daily is None:
            return
        for name in names:
            if self.daily.remaining(name) <= 0:
                raise _budget_exhausted(name, self._wall_clock())

    def _spend_daily(self, names: tuple[str, ...]) -> None:
        """Check every counter once more and spend one from each, as one step."""
        if self.daily is None or not names:
            return
        with self._daily_lock:
            for name in names:  # another thread may have spent the last one meanwhile
                if self.daily.remaining(name) <= 0:
                    raise _budget_exhausted(name, self._wall_clock())
            for name in names:
                self.daily.spend(name, 1)

    def before_request(
        self,
        kind: str,
        worker: bool = False,
        *,
        url: str | None = None,
        uncapped: bool = False,
    ) -> float:
        """Everything that must happen before a request is sent; return seconds waited.

        ``url`` names the target. A URL on ``archive.org`` (or a subdomain) is
        always a Wayback request, whatever ``kind`` says; without a URL the
        Wayback kinds are taken to be for the Archive and the others are not
        checked for holds, pacing or daily limits.

        In this order (contract section 4.3):

        1. the kind is checked (``ValueError``) and taken from the URL for the
           Archive;
        2. a Wayback request with no ``answer_budget`` open must say
           ``worker=True`` or ``uncapped=True`` (else ``RuntimeError``);
        3. the Archive lock, when the ``Net`` has one (``ArchiveBusy``);
        4. the uplink: ``Offline`` at once when offline and no probe is due
           (a ``live`` request never probes);
        5. a hold on the host, for every kind except ``live``
           (``RateLimited``);
        6. the daily limits of ``daily_names(url, kind)``: ``BudgetExhausted``
           when one has none left; nothing is spent yet. Workers and
           ``uncapped`` requests are not exempt;
        7. the per-answer budget, for Wayback requests while one is open
           (``CapExceeded``);
        8. the probe slot, taken only now; then the buckets (``cdx``: the cdx
           pool; ``wayback_page``: the worker bucket for ``worker=True``, then
           the page bucket; ``other`` to a paced host: its host bucket);
        9. the hold and the uplink once more, which may have changed while
           this request waited;
        10. the daily counters are checked once more and spent, one each: the
            request is about to go out. A daily spend is never refunded.

        A request refused after its per-answer spend gets that spend back.
        """
        self._check_kind(kind)
        kind = archive_kind(url) or kind
        wayback = kind in WAYBACK_KINDS
        budget = _BUDGET.get() if wayback else None
        if wayback and budget is None and not (worker or uncapped):
            raise RuntimeError(
                "a Wayback request outside answer_budget(): open one for the tool call, "
                "or pass worker=True (the frontier worker) or uncapped=True"
            )
        if wayback and self.archive_lock is not None and not self.archive_lock.acquire():
            raise ArchiveBusy(
                f"another pastsearch process holds {self.archive_lock.path}; "
                "Wayback traffic goes through that process (brief §5)"
            )
        offline, generation, probe_due = self.uplink.state()
        if offline and (kind == "live" or not probe_due):
            raise self._offline_error()
        self._raise_if_held(kind, url)
        names = daily_names(url, kind)
        self._raise_if_daily_spent(names)
        if budget is not None:
            budget.spend()
        try:
            if offline and not self.uplink.take_probe():
                raise self._offline_error()  # another request took the probe first
            waited = 0.0
            if kind == "cdx":
                waited += self.cdx_bucket.acquire()
            elif kind == "wayback_page":
                # The slower worker bucket first, so the shared page bucket's slot
                # is taken just before the request goes out.
                if worker:
                    waited += self.worker_bucket.acquire()
                waited += self.page_bucket.acquire()
            elif kind == "other":
                bucket = self._host_bucket(url)
                if bucket is not None:
                    waited += bucket.acquire()
            # A 429 or an outage may have arrived while this request waited.
            self._raise_if_held(kind, url)
            if self.uplink.went_offline_since(generation):
                raise self._offline_error(" while this request waited")
            self._spend_daily(names)
        except BaseException:
            if budget is not None:
                budget.refund()
            raise
        if wayback:
            with self._lock:
                self._wayback_requests += 1
        return waited

    def after_request(
        self,
        kind: str,
        ok: bool,
        retry_after: float | None = None,
        *,
        url: str | None = None,
    ) -> None:
        """Record the outcome of a request; pure accounting, it never raises for the outcome.

        ``ok`` True means an HTTP response came back (any status): the uplink is
        up. False means an infrastructure failure, which counts towards the
        offline detector unless the request was ``live`` (a URL on the Archive
        is never live). ``retry_after`` (seconds) reports a rate limit and
        starts a hold on the target of at least ``MIN_RETRY_AFTER`` seconds
        (``DEFAULT_RETRY_AFTER`` for zero or less), saved like every hold; the
        caller then raises ``RateLimited`` itself and does not retry.
        """
        self._check_kind(kind)
        kind = archive_kind(url) or kind
        if ok:
            self.uplink.record_success()
        elif kind != "live":
            self.uplink.record_failure(self._hold_target(kind, url))
        if retry_after is not None:
            target = self._hold_target(kind, url)
            if target is not None:
                self._apply_hold(target, _hold_seconds(retry_after))

    def _offline_error(self, why: str = "") -> Offline:
        return Offline(
            f"uplink offline after repeated network failures{why}; next probe in "
            f"{self.uplink.seconds_to_probe():.0f} s"
        )

    # ------------------------------------------------------------------ get

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        kind: str = "other",
        worker: bool = False,
        timeout: float | None = None,
        follow_redirects: bool = True,
        uncapped: bool = False,
    ) -> httpx.Response:
        """GET ``url`` with every manner applied. Never retries.

        ``kind``: ``cdx`` (the Archive's cdx pool), ``wayback_page`` (Wayback
        replay), ``other`` (Common Crawl, Arquivo.pt, HN, SearXNG) or ``live``
        (the open web). A request to ``archive.org`` is a Wayback request
        whatever the kind. Redirects are followed one hop at a time, and each
        hop is accounted for as a request of its own: it spends from the
        budget and the daily counters, waits on the bucket and honours holds
        by its own target. ``timeout`` may shorten the configured time-out,
        never lengthen it; it bounds each read and also the whole exchange
        (all hops, bodies included, bucket waits excluded). A body over
        ``cfg.max_body_bytes`` is refused.

        Raises ``Offline``, ``RateLimited`` (a hold in force, or one this
        answer started: see the Archive 429 policy and the lane-host 429 in
        the module docstring), ``BudgetExhausted``, ``CapExceeded``,
        ``ArchiveBusy`` or ``NetError`` (also for a redirect from the Archive
        to another host, which is never followed); any other HTTP status
        comes back as the response, with ``history`` holding the hops before
        it.
        """
        self._check_kind(kind)
        self._check_url(url)
        limit = self.cfg.timeout_seconds
        request_timeout: httpx.Timeout | Any = httpx.USE_CLIENT_DEFAULT
        if timeout is not None:
            limit = min(max(float(timeout), 0.001), limit)
            request_timeout = httpx.Timeout(limit)
        send_headers = dict(headers or {})
        for name in [n for n in send_headers if n.lower() == "user-agent"]:
            del send_headers[name]  # we always identify ourselves the same way
        try:
            request = self.client.build_request(
                "GET", url, params=params, headers=send_headers or None, timeout=request_timeout
            )
        except (httpx.InvalidURL, ValueError, TypeError) as exc:
            raise NetError(f"invalid URL {url!r}: {exc}", url=url) from exc

        history: list[httpx.Response] = []
        time_left = limit
        while True:
            hop_url = str(request.url)
            if history:
                self._check_url(hop_url)  # a redirect to ftp: or mailto: is not followed
                if archive_kind(str(history[-1].url)) is not None and archive_kind(hop_url) is None:
                    # The Archive answers for captures; a redirect out of it would send a
                    # request to a third-party host (in shared mode too). Not followed.
                    raise NetError(
                        f"GET {url}: a redirect from the Archive to another host was not followed",
                        url=url,
                    )
            hop_kind = self._hop_kind(kind, hop_url, first=not history)
            self.before_request(hop_kind, worker, url=hop_url, uncapped=uncapped)
            started = self._clock()
            response = self._send_hop(request, hop_kind, hop_url, deadline=started + time_left)
            time_left -= max(0.0, self._clock() - started)
            response.history = list(history)
            self._raise_if_rate_limited(response, hop_kind, hop_url)
            self.after_request(hop_kind, ok=True, url=hop_url)
            next_request = response.next_request
            if not follow_redirects or next_request is None:
                return response
            history.append(response)
            if len(history) > self.client.max_redirects:
                raise NetError(
                    f"GET {url}: more than {self.client.max_redirects} redirects", url=url
                )
            request = next_request

    @staticmethod
    def _check_url(url: str) -> None:
        """A malformed or non-http(s) URL: ``NetError`` before any accounting."""
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, ValueError, TypeError) as exc:
            raise NetError(f"invalid URL {url!r}: {exc}", url=url) from exc
        if parsed.scheme not in ("http", "https") or not parsed.host:
            # A bad URL says nothing about the uplink, so it spends no budget.
            raise NetError(f"not an http(s) URL: {url!r}", url=url)

    @staticmethod
    def _hop_kind(kind: str, url: str, *, first: bool) -> str:
        """The kind of one hop: by its host for the Archive, else the caller's kind.

        A redirect that leaves the Archive is not a Wayback request any more;
        it counts as ``other`` infrastructure.
        """
        derived = archive_kind(url)
        if derived is not None:
            return derived
        if first or kind not in WAYBACK_KINDS:
            return kind
        return "other"

    def _send_hop(
        self, request: httpx.Request, kind: str, url: str, *, deadline: float
    ) -> httpx.Response:
        """Send one request (no redirect following) and read its body within the limits."""
        try:
            response = self.client.send(request, stream=True, follow_redirects=False)
        except httpx.UnsupportedProtocol as exc:
            # A bad URL (ftp:, mailto:) says nothing about the uplink.
            raise NetError(f"unsupported URL {url!r}: {exc}", url=url) from exc
        except httpx.TransportError as exc:
            self.after_request(kind, ok=False, url=url)
            timed_out = isinstance(exc, httpx.TimeoutException)
            what = "timed out" if timed_out else f"failed ({type(exc).__name__})"
            raise NetError(f"GET {url} {what}: {exc}", url=url, timed_out=timed_out) from exc
        except httpx.HTTPError as exc:
            # The far end answered, but not in a way we can use.
            self.after_request(kind, ok=True, url=url)
            raise NetError(f"GET {url} failed ({type(exc).__name__}): {exc}", url=url) from exc
        except (httpx.InvalidURL, ValueError) as exc:
            # A malformed URL (httpx raises either) says nothing about the uplink.
            raise NetError(f"invalid URL {url!r}: {exc}", url=url) from exc
        try:
            body = self._read_body(response, kind, url, deadline)
        finally:
            response.close()
        # What Response.read() would have set; the body is already decoded.
        response._content = body  # noqa: SLF001
        return response

    def _read_body(self, response: httpx.Response, kind: str, url: str, deadline: float) -> bytes:
        """The decoded body, at most ``max_body_bytes``, read before ``deadline``."""
        cap = int(self.cfg.max_body_bytes)
        declared = response.headers.get("Content-Length", "").strip()
        if declared.isdigit() and int(declared) > cap:
            self.after_request(kind, ok=True, url=url)
            raise NetError(
                f"GET {url}: the body is {declared} bytes, over max_body_bytes={cap}",
                url=url,
                too_large=True,
            )
        chunks: list[bytes] = []
        total = 0
        late = self._clock() > deadline
        try:
            if not late:
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > cap:
                        break
                    chunks.append(chunk)
                    if self._clock() > deadline:
                        late = True
                        break
        except httpx.TransportError as exc:
            self.after_request(kind, ok=False, url=url)
            timed_out = isinstance(exc, httpx.TimeoutException)
            what = "timed out" if timed_out else f"failed ({type(exc).__name__})"
            raise NetError(
                f"GET {url} {what} while reading: {exc}", url=url, timed_out=timed_out
            ) from exc
        except httpx.HTTPError as exc:  # an undecodable body: the far end answered
            self.after_request(kind, ok=True, url=url)
            raise NetError(f"GET {url} failed ({type(exc).__name__}): {exc}", url=url) from exc
        if total > cap:
            self.after_request(kind, ok=True, url=url)
            raise NetError(
                f"GET {url}: the body is over max_body_bytes={cap}", url=url, too_large=True
            )
        if late:
            # A trickle that keeps every read under the time-out still has to end.
            self.after_request(kind, ok=False, url=url)
            raise NetError(
                f"GET {url} timed out: the whole exchange took longer than the time-out",
                url=url,
                timed_out=True,
            )
        return b"".join(chunks)

    # ------------------------------------------------------ rate-limit answers

    def _raise_if_rate_limited(self, response: httpx.Response, kind: str, url: str) -> None:
        """Start a hold and raise ``RateLimited`` for a rate-limit answer; else return.

        An Archive answer (a Wayback kind) counts when it is a 429, or a 503
        carrying a ``Retry-After`` header: the Archive 429 policy applies. A
        429 from a ``LANE_HOSTS`` host on a request of kind ``other`` holds
        that host. Everything else (a 503 or 403 from a lane host, any status
        from another host) comes back to the caller as a response.
        """
        status = response.status_code
        if kind in WAYBACK_KINDS:
            if status == 429 or (status == 503 and response.headers.get("Retry-After") is not None):
                self._archive_rate_limited(response)
            return
        if kind == "other" and status == 429 and lane_of_host(url) is not None:
            self._lane_rate_limited(response, url)

    def _retry_reference(self, response: httpx.Response) -> datetime:
        """What an HTTP-date ``Retry-After`` is measured against: the response's ``Date``, else now."""
        served = _http_date(response.headers.get("Date"))
        return served if served is not None else datetime.fromtimestamp(self._wall_clock(), UTC)

    def _archive_rate_limited(self, response: httpx.Response) -> NoReturn:
        """The Archive 429 policy (contract section 4.3); always raises ``RateLimited``."""
        retry = _usable_retry_after(
            response.headers.get("Retry-After"), self._retry_reference(response)
        )
        wall = self._wall_clock()
        today = _utc_day(wall)
        with self._lock:
            record = self._archive_429
            if record is None or record.get("day") != today:
                record = {"day": today, "count": 0, "next_default_s": ARCHIVE_429_FIRST_HOLD}
            count = int(record["count"]) + 1
            next_default = float(record["next_default_s"])
            if count >= ARCHIVE_429_STRIKES:
                hold = max(MIN_RETRY_AFTER, _seconds_to_utc_midnight(wall))
            elif retry is not None:
                hold = retry
            else:
                hold = next_default
                next_default = min(2 * next_default, MAX_RETRY_AFTER)
            self._archive_429 = {"day": today, "count": count, "next_default_s": next_default}
        self.uplink.record_success()  # the far end answered
        left = self._apply_hold(ARCHIVE_HOST, min(hold, MAX_RETRY_AFTER))
        raise RateLimited(
            f"{ARCHIVE_HOST} answered HTTP {response.status_code}; "
            f"holding requests for {left:.0f} s",
            retry_after=left,
            host=ARCHIVE_HOST,
        )

    def _lane_rate_limited(self, response: httpx.Response, url: str) -> NoReturn:
        """A 429 from a lane host: hold that host (Retry-After, else 900 s) and raise."""
        retry = _usable_retry_after(
            response.headers.get("Retry-After"), self._retry_reference(response)
        )
        target = _hold_key(host_of(url))
        self.uplink.record_success()  # the far end answered
        left = self._apply_hold(target, retry if retry is not None else LANE_429_HOLD)
        raise RateLimited(
            f"{target} answered HTTP 429; holding requests for {left:.0f} s",
            retry_after=left,
            host=target,
        )


def _read_archive_429(record: object) -> dict[str, Any] | None:
    """A saved Archive 429 count as a clean dict, or None when it is missing or unreadable."""
    if not isinstance(record, Mapping):
        return None
    day, count, next_default = (
        record.get("day"),
        record.get("count"),
        record.get("next_default_s"),
    )
    if not isinstance(day, str) or len(day) != 10:
        return None
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if not _finite_number(next_default):
        return None
    clamped = min(max(float(next_default), ARCHIVE_429_FIRST_HOLD), MAX_RETRY_AFTER)
    return {"day": day, "count": count, "next_default_s": clamped}
