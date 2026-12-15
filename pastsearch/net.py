"""The single choke point for every remote request (brief section 5).

Every lane sends through ``Net.get`` (or, for a different HTTP backend such as
the EDGI ``wayback`` package, wraps its own call in ``Net.before_request`` and
``Net.after_request``), so the manners towards the Internet Archive hold in
one place:

* one ``httpx.Client`` with the configured time-out (15 s connect and read by
  default), redirects followed, and ``User-Agent: pastsearch/<version>
  (+<contact>)`` on every request;
* token buckets with even spacing: CDX and availability calls at
  ``cdx_per_minute``, Wayback page fetches at ``tool_fetch_per_second``, and
  page fetches from the frontier worker additionally at
  ``worker_fetch_per_second``. The buckets live on the ``Net`` object, and the
  application keeps one ``Net`` per process, so tools and the worker share them;
* the per-answer cap: an ``AnswerBudget`` carried in a ``ContextVar`` that every
  Wayback request spends from (cached results never reach this module, so they
  never count). ``answer_budget`` is re-entrant and ``submit_in_context`` carries
  the budget into worker threads, so one tool call chain shares one cap. With no
  budget open (the frontier worker between answers) there is no per-answer cap;
  the worker's daily budget lives in the store;
* the offline detector (``Uplink``): it flips after ``offline_after_failures``
  consecutive infrastructure failures, lets one probe through per
  ``offline_probe_seconds`` while offline, and flips back on the next response.
  While offline a request fails at once with ``Offline``: it never hangs.
  Failures of the open web (kind ``live``) never count: a dead blog is not an
  outage;
* rate-limit holds: a 429 (or a 503 carrying ``Retry-After``) from the Archive
  holds every further request to it until the time has passed. Nothing in this
  module ever retries; the caller decides what to do next.

Clocks and sleeps are injectable so the tests never really sleep.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from pastsearch.config import Config
from pastsearch.util import host_of

__all__ = [
    "ARCHIVE_HOST",
    "DEFAULT_PER_ANSWER_CAP",
    "DEFAULT_RETRY_AFTER",
    "KINDS",
    "WAYBACK_KINDS",
    "AnswerBudget",
    "CapExceeded",
    "Net",
    "NetError",
    "Offline",
    "PastsearchError",
    "RateLimited",
    "TokenBucket",
    "Uplink",
    "answer_budget",
    "current_budget",
    "parse_retry_after",
    "submit_in_context",
]

KINDS = frozenset({"cdx", "wayback_page", "other", "live"})
WAYBACK_KINDS = frozenset({"cdx", "wayback_page"})
DEFAULT_RETRY_AFTER = 60.0  # seconds, when a 429 carries no usable Retry-After
MAX_RETRY_AFTER = 86400.0  # a hold never lasts longer than a day, whatever the header says
DEFAULT_PER_ANSWER_CAP = 6
# web.archive.org (CDX, replay) and archive.org (availability) are one service:
# a rate limit from either holds both.
ARCHIVE_HOST = "archive.org"

# ---------------------------------------------------------------- exceptions


class PastsearchError(Exception):
    """Base class of every error pastsearch raises on purpose."""


class Offline(PastsearchError):
    """The uplink is down (or presumed down) and no probe is due: nothing was sent."""


class NetError(PastsearchError):
    """A request failed below HTTP: connection refused, DNS failure, time-out, bad URL."""

    def __init__(self, message: str, *, url: str | None = None, timed_out: bool = False) -> None:
        super().__init__(message)
        self.url = url
        self.timed_out = timed_out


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

    ``threshold`` consecutive infrastructure failures flip it offline; the next
    success flips it back. While offline, ``allow_attempt`` lets one probe
    through per ``probe_seconds`` (the first one ``probe_seconds`` after the
    flip) and refuses everything else.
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
        self._offline = False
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

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._offline = False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if not self._offline and self._failures >= self.threshold:
                self._offline = True
                self._next_probe = self._clock() + self.probe_seconds

    def allow_attempt(self) -> bool:
        """True when a request may be sent now; while offline this takes the probe slot."""
        with self._lock:
            if not self._offline:
                return True
            now = self._clock()
            if now >= self._next_probe:
                self._next_probe = now + self.probe_seconds
                return True
            return False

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


def parse_retry_after(value: str | None, default: float = DEFAULT_RETRY_AFTER) -> float:
    """Seconds from a ``Retry-After`` header (delta-seconds or an HTTP date).

    A missing or unreadable value gives ``default``; the result is clamped to
    0 .. one day.
    """
    if value is None or not value.strip():
        return default
    text = value.strip()
    seconds: float
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return default
        if when is None:
            return default
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    if seconds != seconds:  # NaN
        return default
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _hold_key(host: str) -> str:
    if host == ARCHIVE_HOST or host.endswith("." + ARCHIVE_HOST):
        return ARCHIVE_HOST
    return host


# ---------------------------------------------------------------------- Net


class Net:
    """Every remote request pastsearch makes goes through one of these."""

    def __init__(
        self,
        cfg: Config,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self.client = httpx.Client(
            timeout=httpx.Timeout(cfg.timeout_seconds),
            headers={"User-Agent": cfg.user_agent},
            follow_redirects=True,
            transport=transport,
        )
        self.uplink = Uplink(cfg.offline_after_failures, cfg.offline_probe_seconds, clock)
        self.cdx_bucket = TokenBucket(cfg.cdx_per_minute / 60.0, clock, sleep)
        self.page_bucket = TokenBucket(cfg.tool_fetch_per_second, clock, sleep)
        self.worker_bucket = TokenBucket(cfg.worker_fetch_per_second, clock, sleep)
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
        self.client.close()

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
        until = self._clock() + max(0.0, seconds)
        with self._lock:
            self._holds[key] = max(until, self._holds.get(key, until))

    # ------------------------------------------------- the accounting, split

    def before_request(self, kind: str, worker: bool = False, *, url: str | None = None) -> float:
        """Everything that must happen before a request is sent; return seconds waited.

        In order: the uplink check (``Offline`` at once when offline and no
        probe is due), the rate-limit hold check (``RateLimited`` without
        sending), the per-answer budget (``CapExceeded``), then the token
        buckets. ``url`` names the target; without it the Wayback kinds are
        taken to be for the Archive and the others are not checked for holds.
        """
        self._check_kind(kind)
        if not self.uplink.allow_attempt():
            raise Offline(
                "uplink offline after repeated network failures; next probe in "
                f"{self.uplink.seconds_to_probe():.0f} s"
            )
        target = self._hold_target(kind, url)
        if target is not None:
            left = self.held_for(url, kind)
            if left > 0:
                raise RateLimited(
                    f"{target} asked us to wait; {left:.0f} s left on the hold",
                    retry_after=left,
                    host=target,
                )
        waited = 0.0
        if kind in WAYBACK_KINDS:
            budget = _BUDGET.get()
            if budget is not None:
                budget.spend()
            if kind == "cdx":
                waited += self.cdx_bucket.acquire()
            else:
                # The slower worker bucket first, so the shared page bucket's slot
                # is taken just before the request goes out.
                if worker:
                    waited += self.worker_bucket.acquire()
                waited += self.page_bucket.acquire()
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
        offline detector unless ``kind`` is ``live``. ``retry_after`` (seconds)
        reports a rate limit and starts a hold on the target; the caller then
        raises ``RateLimited`` itself and does not retry.
        """
        self._check_kind(kind)
        if ok:
            self.uplink.record_success()
        elif kind != "live":
            self.uplink.record_failure()
        if retry_after is not None:
            target = self._hold_target(kind, url)
            if target is not None:
                self._set_hold(target, retry_after)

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
    ) -> httpx.Response:
        """GET ``url`` with every manner applied. Never retries.

        ``kind``: ``cdx`` (Wayback CDX and availability), ``wayback_page``
        (Wayback replay), ``other`` (Common Crawl, Arquivo.pt, HN, SearXNG) or
        ``live`` (the open web). ``timeout`` may shorten the configured
        time-out, never lengthen it. Raises ``Offline``, ``RateLimited``,
        ``CapExceeded`` or ``NetError``; any HTTP status otherwise comes back as
        the response.
        """
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, ValueError, TypeError) as exc:
            raise NetError(f"invalid URL {url!r}: {exc}", url=url) from exc
        if parsed.scheme not in ("http", "https") or not parsed.host:
            # Checked before any budget is spent; a bad URL says nothing about the uplink.
            raise NetError(f"not an http(s) URL: {url!r}", url=url)
        self.before_request(kind, worker, url=url)

        limit = self.cfg.timeout_seconds
        request_timeout: httpx.Timeout | Any = httpx.USE_CLIENT_DEFAULT
        if timeout is not None:
            request_timeout = httpx.Timeout(min(max(float(timeout), 0.001), limit))
        send_headers = dict(headers or {})
        for name in [n for n in send_headers if n.lower() == "user-agent"]:
            del send_headers[name]  # we always identify ourselves the same way

        try:
            response = self.client.get(
                url,
                params=params,
                headers=send_headers or None,
                timeout=request_timeout,
                follow_redirects=follow_redirects,
            )
        except httpx.UnsupportedProtocol as exc:
            # A bad URL (ftp:, mailto:) says nothing about the uplink.
            raise NetError(f"unsupported URL {url!r}: {exc}", url=url) from exc
        except httpx.TransportError as exc:
            self.after_request(kind, ok=False, url=url)
            timed_out = isinstance(exc, httpx.TimeoutException)
            what = "timed out" if timed_out else f"failed ({type(exc).__name__})"
            raise NetError(f"GET {url} {what}: {exc}", url=url, timed_out=timed_out) from exc
        except httpx.HTTPError as exc:
            # Too many redirects, an undecodable body: the far end answered.
            self.after_request(kind, ok=True, url=url)
            raise NetError(f"GET {url} failed ({type(exc).__name__}): {exc}", url=url) from exc
        except (httpx.InvalidURL, ValueError) as exc:
            # A malformed URL (httpx raises either) says nothing about the uplink.
            raise NetError(f"invalid URL {url!r}: {exc}", url=url) from exc

        status = response.status_code
        retry_header = response.headers.get("Retry-After")
        limited = kind in WAYBACK_KINDS and (
            status == 429 or (status == 503 and retry_header is not None)
        )
        if limited:
            wait = parse_retry_after(retry_header)
            self.after_request(kind, ok=True, retry_after=wait, url=url)
            target = self._hold_target(kind, url) or host_of(url)
            raise RateLimited(
                f"{target} answered HTTP {status}; holding requests for {wait:.0f} s",
                retry_after=wait,
                host=target,
            )
        self.after_request(kind, ok=True, url=url)
        return response
