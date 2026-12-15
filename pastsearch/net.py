"""The single choke point for every remote request (brief section 5).

Every lane sends through ``Net.get`` (or, for a different HTTP backend such as
the EDGI ``wayback`` package, wraps its own call in ``Net.before_request`` and
``Net.after_request``), so the manners towards the Internet Archive hold in
one place:

* one ``httpx.Client`` with the configured time-out (15 s connect and read by
  default), no proxy taken from the environment, and ``User-Agent:
  pastsearch/<version> (+<contact>)`` on every request. ``Net.get`` also keeps
  an overall deadline of the same length for the whole exchange and refuses a
  body larger than ``max_body_bytes``, so a slow or huge answer cannot hold a
  call (rule 6: never hang on the network);
* accounting per request on the wire, not per call: ``Net.get`` follows
  redirects itself, one hop at a time, and every hop is accounted for on its
  own. The kind of a hop comes from where it goes: anything sent to
  ``archive.org`` or a subdomain is a Wayback request (``cdx`` for the CDX and
  availability APIs, ``wayback_page`` for the rest) whatever kind the caller
  named, so a live URL that redirects into the Wayback Machine is still capped,
  paced and held;
* token buckets with even spacing: CDX and availability calls at
  ``cdx_per_minute``, Wayback page fetches at ``tool_fetch_per_second``, and
  page fetches from the frontier worker additionally at
  ``worker_fetch_per_second``. The buckets live on the ``Net`` object, and the
  application keeps one ``Net`` per process, so tools and the worker share them.
  ``ArchiveLock`` (taken by ``App``) keeps a second process from sending to the
  Archive at the same time;
* the per-answer cap: an ``AnswerBudget`` carried in a ``ContextVar`` that every
  Wayback request spends from (cached results never reach this module, so they
  never count). ``answer_budget`` is re-entrant and ``submit_in_context`` carries
  the budget into worker threads, so one tool call chain shares one cap. A
  Wayback request with no budget open is a programming error (``RuntimeError``)
  unless it says why it may go uncapped: ``worker=True`` (the frontier worker,
  bounded by its daily budget in the store) or ``uncapped=True``;
* the offline detector (``Uplink``): it flips after ``offline_after_failures``
  consecutive infrastructure failures that involve the Archive or at least two
  different hosts, lets one probe through per ``offline_probe_seconds`` while
  offline, and flips back on the next response. While offline a request fails
  at once with ``Offline``: it never hangs. Failures of the open web (kind
  ``live``) never count, and a live request never takes the probe slot: a dead
  blog is not an outage;
* rate-limit holds: a 429 (or a 503 carrying ``Retry-After``) from the Archive
  holds every further request to it for at least ``MIN_RETRY_AFTER`` seconds.
  Holds and the uplink are checked again after the bucket wait, so a request
  that was waiting when the hold began is not sent. Nothing in this module ever
  retries; the caller decides what to do next.

Clocks and sleeps are injectable so the tests never really sleep.
"""

from __future__ import annotations

import contextvars
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, Any

import httpx

from pastsearch.config import MAX_PER_ANSWER_CAP, Config
from pastsearch.util import host_of

__all__ = [
    "ARCHIVE_HOST",
    "DEFAULT_PER_ANSWER_CAP",
    "DEFAULT_RETRY_AFTER",
    "KINDS",
    "MIN_RETRY_AFTER",
    "WAYBACK_KINDS",
    "AnswerBudget",
    "ArchiveBusy",
    "ArchiveLock",
    "CapExceeded",
    "Net",
    "NetError",
    "Offline",
    "PastsearchError",
    "RateLimited",
    "TokenBucket",
    "Uplink",
    "answer_budget",
    "archive_kind",
    "current_budget",
    "parse_retry_after",
    "submit_in_context",
]

KINDS = frozenset({"cdx", "wayback_page", "other", "live"})
WAYBACK_KINDS = frozenset({"cdx", "wayback_page"})
DEFAULT_RETRY_AFTER = 60.0  # seconds, when a 429 carries no usable Retry-After
MIN_RETRY_AFTER = 10.0  # a rate limit always means a real pause, whatever the header says
MAX_RETRY_AFTER = 86400.0  # a hold never lasts longer than a day, whatever the header says
DEFAULT_PER_ANSWER_CAP = MAX_PER_ANSWER_CAP
# web.archive.org (CDX, replay) and archive.org (availability) are one service:
# a rate limit from either holds both.
ARCHIVE_HOST = "archive.org"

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


# --------------------------------------------------------------- kinds by host


def archive_kind(url: str | httpx.URL | None) -> str | None:
    """``cdx`` or ``wayback_page`` for a request to the Internet Archive; None for any other host.

    ``archive.org`` and every subdomain count. The CDX API (``/cdx...``) and
    the availability API (``/wayback/available``) are ``cdx``; everything else
    there (replays, mementos) is ``wayback_page``.
    """
    if url is None:
        return None
    text = str(url)
    host = host_of(text)
    if not host or not (host == ARCHIVE_HOST or host.endswith("." + ARCHIVE_HOST)):
        return None
    try:
        path = httpx.URL(text).path
    except (httpx.InvalidURL, ValueError, TypeError):
        path = ""
    if path.startswith(("/cdx", "/wayback/available")):
        return "cdx"
    return "wayback_page"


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


class AnswerBudget:
    """At most ``cap`` Wayback requests for one answer (one tool call chain). Thread-safe."""

    def __init__(self, cap: int = DEFAULT_PER_ANSWER_CAP) -> None:
        if cap < 0:
            raise ValueError("cap must not be negative")
        self.cap = int(cap)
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
    """
    outer = _BUDGET.get()
    if outer is not None:
        yield outer
        return
    budget = AnswerBudget(DEFAULT_PER_ANSWER_CAP if cap is None else cap)
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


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


class Net:
    """Every remote request pastsearch makes goes through one of these."""

    def __init__(
        self,
        cfg: Config,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        *,
        archive_lock: ArchiveLock | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self.client = httpx.Client(
            timeout=httpx.Timeout(cfg.timeout_seconds),
            headers={"User-Agent": cfg.user_agent},
            follow_redirects=True,
            transport=transport,
            # Proxies only by explicit configuration, never from the environment:
            # an inherited ALL_PROXY must not reroute (or break) the Archive traffic.
            trust_env=False,
        )
        self.uplink = Uplink(cfg.offline_after_failures, cfg.offline_probe_seconds, clock)
        self.cdx_bucket = TokenBucket(cfg.cdx_per_minute / 60.0, clock, sleep)
        self.page_bucket = TokenBucket(cfg.tool_fetch_per_second, clock, sleep)
        self.worker_bucket = TokenBucket(cfg.worker_fetch_per_second, clock, sleep)
        self.archive_lock = archive_lock
        self._lock = threading.Lock()
        self._holds: dict[str, float] = {}
        self._wayback_requests = 0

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
        """Seconds left on a rate-limit hold for this URL's host (0.0 when none)."""
        key = self._hold_target(kind, url)
        if key is None:
            return 0.0
        with self._lock:
            until = self._holds.get(key)
        if until is None:
            return 0.0
        return max(0.0, until - self._clock())

    def status(self) -> dict[str, Any]:
        """A snapshot for ``health()``."""
        now = self._clock()
        with self._lock:
            holds = {k: round(v - now, 1) for k, v in self._holds.items() if v > now}
            sent = self._wayback_requests
        return {
            "offline": self.uplink.offline,
            "consecutive_failures": self.uplink.failures,
            "seconds_to_probe": round(self.uplink.seconds_to_probe(), 1),
            "wayback_requests": sent,
            "rate_limit_holds": holds,
            "archive_lock_held": None if self.archive_lock is None else self.archive_lock.held,
            "user_agent": self.cfg.user_agent,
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

    def _set_hold(self, key: str, seconds: float) -> None:
        until = self._clock() + seconds
        with self._lock:
            self._holds[key] = max(until, self._holds.get(key, until))

    def _raise_if_held(self, kind: str, url: str | None) -> None:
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

    def _offline_error(self, why: str = "") -> Offline:
        return Offline(
            f"uplink offline after repeated network failures{why}; next probe in "
            f"{self.uplink.seconds_to_probe():.0f} s"
        )

    # ------------------------------------------------- the accounting, split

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
        checked for holds.

        In order: a Wayback request with no ``answer_budget`` open must say
        ``worker=True`` or ``uncapped=True`` (else ``RuntimeError``); the Archive
        lock, when the ``Net`` has one (``ArchiveBusy``); the uplink
        (``Offline`` at once when offline and no probe is due; a ``live``
        request never probes); the rate-limit hold (``RateLimited``); the
        per-answer budget (``CapExceeded``); the probe slot, taken only now;
        the token buckets; and once more the hold and the uplink, which may
        have changed while this request waited. A request refused after its
        budget was spent gets the spend back.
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
            # A 429 or an outage may have arrived while this request waited.
            self._raise_if_held(kind, url)
            if self.uplink.went_offline_since(generation):
                raise self._offline_error(" while this request waited")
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
        (``DEFAULT_RETRY_AFTER`` for zero or less); the caller then raises
        ``RateLimited`` itself and does not retry.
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
                self._set_hold(target, _hold_seconds(retry_after))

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

        ``kind``: ``cdx`` (Wayback CDX and availability), ``wayback_page``
        (Wayback replay), ``other`` (Common Crawl, Arquivo.pt, HN, SearXNG) or
        ``live`` (the open web). A request to ``archive.org`` is a Wayback
        request whatever the kind. Redirects are followed one hop at a time,
        and each hop is accounted for as a request of its own: it spends from
        the budget, waits on the bucket and honours holds by its own target.
        ``timeout`` may shorten the configured time-out, never lengthen it; it
        bounds each read and also the whole exchange (all hops, bodies
        included, bucket waits excluded). A body over ``cfg.max_body_bytes``
        is refused. Raises ``Offline``, ``RateLimited``, ``CapExceeded``,
        ``ArchiveBusy`` or ``NetError``; any HTTP status otherwise comes back as
        the response, with ``history`` holding the hops before it.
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

    def _raise_if_rate_limited(self, response: httpx.Response, kind: str, url: str) -> None:
        status = response.status_code
        retry_header = response.headers.get("Retry-After")
        limited = kind in WAYBACK_KINDS and (
            status == 429 or (status == 503 and retry_header is not None)
        )
        if not limited:
            return
        wait = parse_retry_after(retry_header, now=_http_date(response.headers.get("Date")))
        self.after_request(kind, ok=True, retry_after=wait, url=url)
        target = self._hold_target(kind, url) or host_of(url)
        raise RateLimited(
            f"{target} answered HTTP {status}; holding requests for {wait:.0f} s",
            retry_after=wait,
            host=target,
        )
