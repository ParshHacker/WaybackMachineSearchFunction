"""Plain helpers shared by several test modules (the fixtures built on them live in conftest.py).

They are in a module of their own because pytest advises against importing
conftest.py directly.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

# "Now" for most tests: 2026-03-01 12:00:00 UTC, in Unix seconds.
T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC).timestamp()
DAY = 86400.0

Responder = Callable[[httpx.Request], httpx.Response]


class FakeClock:
    """A clock that moves only when a test moves it. Thread-safe.

    One class serves both kinds of clock the library takes: the monotonic clock
    of ``Net`` (and its ``sleep``) and the Unix-seconds clock of ``Store``.
    ``sleep`` records the wait and moves the clock by it, unless the clock is
    ``frozen``; a frozen clock lets the thread tests see every thread at the
    same instant. Nothing ever really sleeps.
    """

    def __init__(self, start: float = T0, *, frozen: bool = False) -> None:
        self.now = float(start)
        self.frozen = frozen
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            if not self.frozen:
                self.now += seconds

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


class FakeServer:
    """An ``httpx.MockTransport`` handler that records every request and the fake time it came.

    ``respond`` builds the answer (default: 200 "ok"); it may raise an
    ``httpx.TransportError`` to play a network failure.
    """

    def __init__(self, clock: Callable[[], float], respond: Responder | None = None) -> None:
        self.clock = clock
        self.respond: Responder = respond or (lambda request: httpx.Response(200, text="ok"))
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
            self.times.append(self.clock())
        return self.respond(request)

    @property
    def calls(self) -> int:
        with self._lock:
            return len(self.requests)

    def hosts(self) -> list[str]:
        """The host of every request, in order."""
        with self._lock:
            return [request.url.host for request in self.requests]


def fail_with(exc_type: type[httpx.TransportError]) -> Responder:
    """A responder that fails every request below HTTP with ``exc_type``."""

    def respond(request: httpx.Request) -> httpx.Response:
        raise exc_type("simulated network failure", request=request)

    return respond
