"""Access tokens, per-caller limits and usage counts for the callers of this server.

``KeyStore`` keeps its own SQLite file (``Config.keys_db_path``) with two tables:

``tokens``
    One row per issued token: an id, the SHA-256 of the token, a label, a plan
    name, when it was created and when (if ever) it was revoked. The token
    itself is random (``secrets.token_urlsafe(32)``), returned once by
    ``create_token`` and never stored.
``usage``
    Counters per (token id, plan, UTC day, route): calls, results returned,
    model tokens in and out, and requests this server sent upstream. Anonymous
    callers are counted together under token id 0 and plan "anonymous"; the
    operator's own token is counted under token id 0 and plan "operator".
    These counts are what any later arrangement with heavy commercial callers
    would be measured from; this module holds no payment logic.

Limits come from the caller's plan (``Config.plans``): requests per minute (at
most that many in any 60 seconds) and per UTC day, 0 meaning unlimited. They
are kept in memory only, for abuse control. A caller with a token is counted
by token. A caller without one is plan "anonymous" and is counted by IP prefix
(/24 for IPv4, /48 for IPv6; an IPv4-mapped IPv6 address counts as IPv4),
through an HMAC-SHA-256 whose key is random, held in memory only and replaced
at each UTC midnight. The prefix itself is never kept, and yesterday's
pseudonyms cannot be linked to today's.

The operator's own token (the value of ``PASTSEARCH_TOKEN``, which the caller
reads from the environment and passes in) authenticates as plan "operator"
with id 0. It is compared in constant time and never stored.

This module must never store or log a token in clear, a question or any other
query text, an IP address or prefix, or the HMAC key; it holds no payment
logic and makes no network request. No column in its database is meant for
query text or addresses, ``meter`` and ``check_limits`` accept only a route
named in a fixed list (``ROUTES``, or the list the server passes), never a
request path, and no error message repeats the value it refuses.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pastsearch.config import PLAN_LIMIT_KEYS, REQUIRED_PLANS

__all__ = [
    "ANONYMOUS_PLAN",
    "ANONYMOUS_TOKEN_ID",
    "MIN_OPERATOR_TOKEN_CHARS",
    "OPERATOR_PLAN",
    "OPERATOR_TOKEN_ID",
    "ROUTES",
    "TOKEN_BYTES",
    "KeyStore",
    "TokenInfo",
]

ANONYMOUS_PLAN = "anonymous"
OPERATOR_PLAN = "operator"
# Ids that no issued token can have (SQLite AUTOINCREMENT starts at 1).
OPERATOR_TOKEN_ID = 0
ANONYMOUS_TOKEN_ID = 0

TOKEN_BYTES = 32  # secrets.token_urlsafe(32): 43 characters, 256 random bits
MIN_OPERATOR_TOKEN_CHARS = 32
MAX_TOKEN_CHARS = 512  # anything longer cannot be a token of ours
MAX_LABEL_CHARS = 200
MAX_ROUTE_CHARS = 200
MAX_COUNT = 2**31  # the most one meter() call may add to one counter
WINDOW_SECONDS = 60.0
SECONDS_PER_DAY = 86400
SCHEMA_VERSION = 1

_IP_KEY_BYTES = 32
_UNKNOWN_ADDRESS = b"unknown"
_MONTH_RE = re.compile(r"(\d{4})-(\d{2})")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    plan TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS usage (
    token_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    day TEXT NOT NULL,
    route TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    results INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    upstream_requests INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (token_id, plan, day, route)
);
"""

_COUNTERS: tuple[str, ...] = ("results", "tokens_in", "tokens_out", "upstream_requests")

# The routes and MCP tools that are limited and metered (DESIGN section 4): the
# HTTP routes by path, the MCP endpoint, and each MCP tool as "mcp:<tool>". The
# list is fixed so that text a caller wrote (a question, a URL, a host) can never
# ride into keys.db inside a route; a server with other routes passes its own
# list to KeyStore(routes=...).
ROUTES: frozenset[str] = frozenset(
    {
        "/healthz",
        "/mcp",
        "/v1/cards",
        "/v1/chat/completions",
        "/v1/coverage",
        "/v1/fetch",
        "/v1/history",
        "/v1/host_as_of",
        "/v1/related",
        "/v1/search",
        "/v1/search_past",
        "/v1/terms",
        "/v1/timeline",
        "/v1/tombstones/version",
        "/v1/trails",
        "/v1/verify",
        "/v1/voices",
        "mcp:ask_past",
        "mcp:fetch",
        "mcp:history",
        "mcp:host_as_of",
        "mcp:search",
        "mcp:search_past",
        "mcp:verify_answer",
    }
)


@dataclass(frozen=True)
class TokenInfo:
    """Who a token belongs to. It never carries the token or its hash.

    ``id`` is the token's row id (1 and up), or 0 for the operator's own token.
    ``created_at`` is ``YYYY-MM-DDTHH:MM:SSZ`` (UTC), or None for the operator's
    token, which lives in the environment. ``revoked`` is True once revoked.
    """

    id: int
    label: str
    plan: str
    created_at: str | None
    revoked: bool


@dataclass
class _Window:
    """One caller's recent calls: their times in the last minute and today's count."""

    recent: deque[float] = field(default_factory=deque)
    day: str = ""
    day_count: int = 0

    def admit(
        self, now: float, day: str, per_minute: int, per_day: int, day_now: float | None = None
    ) -> tuple[bool, int]:
        """Count one call at ``now`` if the limits allow it: ``(allowed, retry_after_s)``.

        ``day`` is the UTC day the call counts on and ``day_now`` the instant it
        was read from (``now`` when None), for the wait until that day ends.
        """
        if self.recent and self.recent[-1] > now:
            # The clock stepped back: move the calls "from the future" back by the
            # size of the step, so the newest one counts as made now. Forgetting
            # them would refill the minute; keeping them where they were would
            # lock the caller out for the size of the step.
            step = self.recent[-1] - now
            self.recent = deque(t - step for t in self.recent)
        cutoff = now - WINDOW_SECONDS
        while self.recent and self.recent[0] <= cutoff:
            self.recent.popleft()
        if self.day != day:
            self.day, self.day_count = day, 0
        refused = False
        wait = 0.0
        if per_minute and len(self.recent) >= per_minute:
            # The call that must leave the window before one more fits.
            refused = True
            wait = self.recent[len(self.recent) - per_minute] + WINDOW_SECONDS - now
        if per_day and self.day_count >= per_day:
            refused = True
            wait = max(wait, _seconds_to_midnight(now if day_now is None else day_now))
        if refused:
            return False, max(1, math.ceil(wait - 1e-9))
        if per_minute:
            self.recent.append(now)
        self.day_count += 1
        return True, 0


class KeyStore:
    """Access tokens, per-caller limits and usage counters, in one SQLite file of its own.

    ``path`` is the database file (its folder is created). ``plans`` maps each
    plan name to ``{"per_minute": n, "per_day": n}`` (whole numbers, 0 meaning
    unlimited) and must include "anonymous" and "operator"; it is copied.
    ``clock`` gives Unix seconds and decides the UTC day of counters, limits
    and the IP key. ``operator_token`` is the operator's own token (the value
    of ``PASTSEARCH_TOKEN``, read by the caller); None or blank means none, and
    a shorter one than ``MIN_OPERATOR_TOKEN_CHARS`` is refused.
    ``max_anonymous_callers`` bounds the IP-prefix pseudonyms tracked at once;
    past it, the least recently seen is forgotten (with its counts).
    ``routes`` is the fixed list of route names ``meter`` and ``check_limits``
    accept (None: ``ROUTES``); each must be a valid route name.

    Bad arguments raise ValueError. One KeyStore may be shared by many threads.
    Several processes (the server and the CLI) may share the file. Limits are
    per KeyStore: two processes each enforce their own.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        plans: Mapping[str, Mapping[str, int]],
        clock: Callable[[], float] = time.time,
        operator_token: str | None = None,
        *,
        max_anonymous_callers: int = 100_000,
        routes: Iterable[str] | None = None,
    ) -> None:
        if not isinstance(path, str | os.PathLike):
            raise ValueError(f"path must be a file path, got {path!r}")
        if not callable(clock):
            raise ValueError("clock must be a callable returning Unix seconds")
        if (
            isinstance(max_anonymous_callers, bool)
            or not isinstance(max_anonymous_callers, int)
            or max_anonymous_callers < 1
        ):
            raise ValueError(
                f"max_anonymous_callers must be a whole number of at least 1, "
                f"got {max_anonymous_callers!r}"
            )
        self._plans = _check_plans(plans)
        self._routes = _check_routes(routes)
        self._operator_digest = _operator_digest(operator_token)
        self._clock = clock
        self._max_anonymous = max_anonymous_callers

        # In memory only: the IP key, its UTC day, and every caller's window.
        self._limit_lock = threading.Lock()
        self._ip_key = b""
        self._ip_key_day: str | None = None
        self._token_windows: dict[tuple[int, str], _Window] = {}
        self._anonymous_windows: OrderedDict[bytes, _Window] = OrderedDict()
        # Yesterday's key and windows, kept for one minute after the rotation so
        # a caller's last minute before midnight still counts after it.
        self._previous_ip_key: bytes | None = None
        self._previous_windows: dict[bytes, _Window] = {}
        self._rotated_at = 0.0
        # The latest clock reading check_limits has seen: its UTC day is the limit day.
        self._limit_high_water = float("-inf")

        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db_lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None
        )
        try:
            with self._db_lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=30000")
                self._conn.executescript(_SCHEMA)
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        except BaseException:
            self._conn.close()
            raise

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Close the database. Safe to call twice; the store is unusable afterwards."""
        with self._db_lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> KeyStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --------------------------------------------------------------- tokens

    def create_token(self, label: str, plan: str = "free") -> str:
        """Issue a new token for ``plan`` and return it. It is shown this once and never stored.

        ``label`` (stripped, 1 to 200 printable characters on one line) says
        whom the token is for. ``plan`` must be a plan of this store other
        than "anonymous" and "operator". Anything else raises ValueError.
        """
        label = _check_label(label)
        if not isinstance(plan, str) or plan in REQUIRED_PLANS or plan not in self._plans:
            issuable = sorted(name for name in self._plans if name not in REQUIRED_PLANS)
            raise ValueError(f"plan must be one of {', '.join(issuable) or '(none)'}, got {plan!r}")
        token = secrets.token_urlsafe(TOKEN_BYTES)
        created_at = _iso(self._now())
        with self._db_lock:
            self._conn.execute(
                "INSERT INTO tokens(token_hash, label, plan, created_at) VALUES (?, ?, ?, ?)",
                (_hash_hex(token), label, plan, created_at),
            )
        return token

    def authenticate(self, token: str) -> TokenInfo | None:
        """Who ``token`` belongs to, or None when it is unknown, revoked or empty.

        The operator's own token gives ``TokenInfo(0, "operator", "operator",
        None, False)``; it is compared as a SHA-256 digest with
        ``hmac.compare_digest``, so the time taken does not depend on how much
        of it matched. An issued token is looked up by its SHA-256. Surrounding
        white space is ignored. A token that is not text raises ValueError.
        """
        if not isinstance(token, str):
            raise ValueError("token must be text")
        token = token.strip()
        if not token or len(token) > MAX_TOKEN_CHARS:
            return None
        digest = hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()
        if self._operator_digest is not None and hmac.compare_digest(digest, self._operator_digest):
            return TokenInfo(OPERATOR_TOKEN_ID, OPERATOR_PLAN, OPERATOR_PLAN, None, False)
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id, label, plan, created_at, revoked_at FROM tokens WHERE token_hash = ?",
                (digest.hex(),),
            ).fetchone()
        if row is None or row[4] is not None:
            return None
        return TokenInfo(row[0], row[1], row[2], row[3], False)

    def revoke(self, token_id: int) -> bool:
        """Revoke the issued token ``token_id``: True if it was live and is now revoked.

        False for an unknown id, a token already revoked, and id 0 (the
        operator's token lives in the environment; unset it there). A
        ``token_id`` that is not a whole number raises ValueError.
        """
        if isinstance(token_id, bool) or not isinstance(token_id, int):
            raise ValueError(f"token_id must be a whole number, got {token_id!r}")
        if token_id <= 0:
            return False
        with self._db_lock:
            cursor = self._conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (_iso(self._now()), token_id),
            )
        return cursor.rowcount == 1

    def list_tokens(self) -> list[TokenInfo]:
        """Every issued token, revoked ones included, oldest first. Never the token or its hash."""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT id, label, plan, created_at, revoked_at FROM tokens ORDER BY id"
            ).fetchall()
        return [TokenInfo(r[0], r[1], r[2], r[3], r[4] is not None) for r in rows]

    def tokens_configured(self) -> bool:
        """True when the operator's token is set or any issued token is still live."""
        if self._operator_digest is not None:
            return True
        with self._db_lock:
            row = self._conn.execute(
                "SELECT 1 FROM tokens WHERE revoked_at IS NULL LIMIT 1"
            ).fetchone()
        return row is not None

    # --------------------------------------------------------------- limits

    def check_limits(
        self, token_info: TokenInfo | None, client_ip: str | None, route: str
    ) -> tuple[bool, int]:
        """Whether this caller may make one more request now: ``(allowed, retry_after_s)``.

        The limits are the per-minute and per-day numbers of the caller's plan
        (0 meaning unlimited); a token whose plan no longer exists gets the
        "anonymous" limits. A caller with ``token_info`` is counted by token, a
        caller without one (plan "anonymous") by the pseudonym of its IP
        prefix (``anonymous_id``); a ``client_ip`` that is None or not an
        address shares one bucket with every other such caller. Per minute
        means at most that many allowed calls in any 60 seconds; per day means
        per UTC day. An allowed call is counted; a refused one is not, so
        retrying early never extends the wait.

        ``retry_after_s`` is 0 when allowed, else the whole seconds (rounded
        up, at least 1) until a call would be allowed: when the oldest call in
        the minute leaves it, or the next UTC midnight when the day is spent,
        whichever is later. The minute window of an anonymous caller carries
        over the UTC midnight at which its pseudonym changes (its day count
        does not). The limits cover all routes together; ``route`` is checked
        like ``meter``'s. A ``token_info`` that is not a TokenInfo or None, a
        ``client_ip`` that is not text or None, or a bad route raise
        ValueError.

        A clock that steps back (an NTP correction, a restored snapshot) can
        only delay a caller, never refill the limits: the calls of the last
        minute move back with the step (so the wait is at most a minute), and
        the limit day is that of the latest time seen, so stepping back across
        UTC midnight does not reopen the earlier day.
        """
        _check_token_info(token_info)
        _check_client_ip(client_ip)
        self._check_route(route)
        per_minute, per_day = self._limits_for(token_info)
        now = self._now()
        with self._limit_lock:
            # The limit day never goes back: after a clock step back across UTC
            # midnight the calls still count on the later day, so the step
            # cannot hand out a second allowance (the usage day of ``meter``
            # keeps the wall clock).
            self._limit_high_water = max(self._limit_high_water, now)
            day_now = self._limit_high_water
            day = _utc_day(day_now)
            self._rotate_ip_key(day, day_now)
            if per_minute == 0 and per_day == 0:
                return True, 0  # unlimited: nothing to remember
            window = self._window_for(token_info, client_ip)
            return window.admit(now, day, per_minute, per_day, day_now)

    def anonymous_id(self, client_ip: str | None) -> str:
        """Today's pseudonym for the IP prefix of ``client_ip``: 64 hex digits.

        It is the HMAC-SHA-256 of the /24 (IPv4) or /48 (IPv6) prefix under a
        random key held in memory only and replaced at each UTC midnight, so
        callers in one prefix share it for the day and it cannot be linked to
        the next day's. None or text that is not an address gives the one
        pseudonym of unknown addresses. Useful for abuse logs that must not
        hold addresses. A ``client_ip`` that is not text or None raises ValueError.
        """
        _check_client_ip(client_ip)
        now = self._now()
        with self._limit_lock:
            # The same never-backward day as check_limits, so the two never undo
            # each other's key rotation after a clock step back.
            self._limit_high_water = max(self._limit_high_water, now)
            day_now = self._limit_high_water
            self._rotate_ip_key(_utc_day(day_now), day_now)
            return self._pseudonym(client_ip).hex()

    def _limits_for(self, token_info: TokenInfo | None) -> tuple[int, int]:
        plan = ANONYMOUS_PLAN if token_info is None else token_info.plan
        limits = self._plans.get(plan) or self._plans[ANONYMOUS_PLAN]
        return limits["per_minute"], limits["per_day"]

    def _rotate_ip_key(self, day: str, now: float) -> None:
        """Replace the IP key when the UTC day changed (caller holds the limit lock).

        The old key and its windows are kept for ``WINDOW_SECONDS`` more, in
        memory only, so ``_window_for`` can carry a caller's last minute over
        midnight; then both are dropped and yesterday's pseudonyms can never
        match again.
        """
        if day != self._ip_key_day:
            if self._ip_key_day is not None:
                self._previous_ip_key = self._ip_key
                self._previous_windows = dict(self._anonymous_windows)
            self._ip_key = secrets.token_bytes(_IP_KEY_BYTES)
            self._ip_key_day = day
            self._rotated_at = now
            self._anonymous_windows.clear()
        elif self._previous_ip_key is not None and not (
            0.0 <= now - self._rotated_at < WINDOW_SECONDS
        ):
            self._previous_ip_key = None
            self._previous_windows = {}

    def _pseudonym(self, client_ip: str | None, key: bytes | None = None) -> bytes:
        secret = self._ip_key if key is None else key
        return hmac.new(secret, _prefix_bytes(client_ip), hashlib.sha256).digest()

    def _window_for(self, token_info: TokenInfo | None, client_ip: str | None) -> _Window:
        """The window of this caller, created on first sight (caller holds the limit lock)."""
        if token_info is not None:
            key = (token_info.id, token_info.plan)
            window = self._token_windows.get(key)
            if window is None:
                window = self._token_windows[key] = _Window()
            return window
        pseudonym = self._pseudonym(client_ip)
        window = self._anonymous_windows.get(pseudonym)
        if window is None:
            window = self._anonymous_windows[pseudonym] = _Window()
            if self._previous_ip_key is not None:
                # Just after midnight: the calls of the last minute still count.
                before = self._pseudonym(client_ip, self._previous_ip_key)
                old = self._previous_windows.pop(before, None)
                if old is not None:
                    window.recent = deque(old.recent)
            while len(self._anonymous_windows) > self._max_anonymous:
                self._anonymous_windows.popitem(last=False)
        else:
            self._anonymous_windows.move_to_end(pseudonym)
        return window

    # ---------------------------------------------------------------- usage

    def meter(
        self,
        token_info: TokenInfo | None,
        route: str,
        results: int = 0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        upstream_requests: int = 0,
    ) -> None:
        """Count one served call on ``route``, with what it returned and cost.

        The counters are keyed by (token id, plan, UTC day, route): the
        token's id and plan, or 0 and "anonymous" for a caller without a
        token (all anonymous callers in one total). ``results`` is how many
        results were returned, ``tokens_in``/``tokens_out`` the librarian's
        model tokens, ``upstream_requests`` the requests this server sent to
        archives for the call. ``route`` names the route or tool, never the
        request path: it must be one of this store's routes (``ROUTES`` by
        default: ``/v1/search_past``, ``mcp:search_past``, ...), so no text a
        caller wrote can ride in it. Counts are whole numbers from 0 to 2**31.
        Anything else raises ValueError (whose message never repeats the
        refused route), and nothing is counted.
        """
        _check_token_info(token_info)
        self._check_route(route)
        counts = {
            "results": results,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "upstream_requests": upstream_requests,
        }
        for name, value in counts.items():
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_COUNT:
                raise ValueError(
                    f"{name} must be a whole number from 0 to {MAX_COUNT}, got {value!r}"
                )
        if token_info is None:
            token_id, plan = ANONYMOUS_TOKEN_ID, ANONYMOUS_PLAN
        else:
            token_id, plan = token_info.id, token_info.plan
        day = _utc_day(self._now())
        with self._db_lock:
            self._conn.execute(
                "INSERT INTO usage(token_id, plan, day, route, calls, results, tokens_in, "
                "tokens_out, upstream_requests) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?) "
                "ON CONFLICT(token_id, plan, day, route) DO UPDATE SET "
                "calls = calls + 1, results = results + excluded.results, "
                "tokens_in = tokens_in + excluded.tokens_in, "
                "tokens_out = tokens_out + excluded.tokens_out, "
                "upstream_requests = upstream_requests + excluded.upstream_requests",
                (token_id, plan, day, route, *(counts[name] for name in _COUNTERS)),
            )

    def usage_report(self, month: str) -> list[dict[str, Any]]:
        """The usage of ``month`` ("YYYY-MM"), one row per token, plan and route.

        Each row is a dict with ``token_id``, ``label``, ``plan``, ``route``,
        ``calls``, ``results``, ``tokens_in``, ``tokens_out`` and
        ``upstream_requests``, summed over the month's UTC days. Anonymous
        callers form one row per route (token id 0, label and plan
        "anonymous"), the operator's token likewise (token id 0, label and plan
        "operator"). Rows are ordered by token id, plan and route. No query
        text exists to report. A month that is not "YYYY-MM" (01 to 12) raises
        ValueError.
        """
        match = _MONTH_RE.fullmatch(month) if isinstance(month, str) else None
        if match is None or not 1 <= int(match[2]) <= 12:
            raise ValueError(f"month must be YYYY-MM, got {month!r}")
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT u.token_id, t.label, u.plan, u.route, SUM(u.calls), SUM(u.results), "
                "SUM(u.tokens_in), SUM(u.tokens_out), SUM(u.upstream_requests) "
                "FROM usage AS u LEFT JOIN tokens AS t ON t.id = u.token_id AND u.token_id > 0 "
                "WHERE substr(u.day, 1, 7) = ? "
                "GROUP BY u.token_id, u.plan, u.route ORDER BY u.token_id, u.plan, u.route",
                (month,),
            ).fetchall()
        report: list[dict[str, Any]] = []
        for token_id, label, plan, route, calls, *sums in rows:
            report.append(
                {
                    "token_id": token_id,
                    "label": plan if token_id == 0 else label,
                    "plan": plan,
                    "route": route,
                    "calls": calls,
                    **dict(zip(_COUNTERS, sums, strict=True)),
                }
            )
        return report

    # -------------------------------------------------------------- helpers

    def _now(self) -> float:
        return float(self._clock())

    def _check_route(self, route: object) -> None:
        """ValueError unless ``route`` is one of this store's route names; never echoes it."""
        _check_route_shape(route)
        if route not in self._routes:
            raise ValueError(
                "route is not one of this server's routes (keys.ROUTES or KeyStore(routes=...)); "
                "pass the route's name, never the request path"
            )


# ------------------------------------------------------------ module helpers


def _check_plans(plans: object) -> dict[str, dict[str, int]]:
    """``plans`` as fresh plain dicts; ValueError unless it is a valid plans mapping."""
    if not isinstance(plans, Mapping):
        raise ValueError(f"plans must be a mapping of plan name to limits, got {plans!r}")
    checked: dict[str, dict[str, int]] = {}
    for name, limits in plans.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"a plan name must be non-empty text, got {name!r}")
        if not isinstance(limits, Mapping) or set(limits) != set(PLAN_LIMIT_KEYS):
            raise ValueError(
                f"plan {name!r} must be a mapping with exactly the keys "
                f"{', '.join(PLAN_LIMIT_KEYS)}, got {limits!r}"
            )
        values: dict[str, int] = {}
        for key in PLAN_LIMIT_KEYS:
            number = limits[key]
            if isinstance(number, bool) or not isinstance(number, int) or number < 0:
                raise ValueError(
                    f"plan {name!r}: {key} must be a whole number of at least 0 "
                    f"(0 means unlimited), got {number!r}"
                )
            values[key] = number
        checked[name] = values
    missing = [name for name in REQUIRED_PLANS if name not in checked]
    if missing:
        raise ValueError(f"plans must include {', '.join(missing)}")
    return checked


def _operator_digest(token: object) -> bytes | None:
    """The SHA-256 of the operator's token, None when unset; ValueError when weak or not text.

    The error never repeats the token.
    """
    if token is None:
        return None
    if not isinstance(token, str):
        raise ValueError("operator_token must be text or None")
    token = token.strip()
    if not token:
        return None
    if len(token) < MIN_OPERATOR_TOKEN_CHARS:
        raise ValueError(
            f"the operator token must be at least {MIN_OPERATOR_TOKEN_CHARS} characters; "
            'make one with: python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


def _hash_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _check_label(label: object) -> str:
    if not isinstance(label, str):
        raise ValueError(f"label must be text, got {label!r}")
    label = label.strip()
    if not label or len(label) > MAX_LABEL_CHARS or not label.isprintable():
        raise ValueError(
            f"label must be 1 to {MAX_LABEL_CHARS} printable characters on one line, got {label!r}"
        )
    return label


def _check_route_shape(route: object) -> None:
    """ValueError unless ``route`` looks like a route name; the message names the fault only."""
    if not isinstance(route, str):
        raise ValueError(f"route must be text, got a {type(route).__name__}")
    if not 1 <= len(route) <= MAX_ROUTE_CHARS:
        raise ValueError(f"route must be 1 to {MAX_ROUTE_CHARS} characters long")
    if not route.isascii() or not route.isprintable():
        raise ValueError("route must be printable ASCII")
    if any(ch in route for ch in " ?#"):
        raise ValueError("route holds a space, '?' or '#': pass the route's name, never a query")


def _check_routes(routes: object) -> frozenset[str]:
    """The route names a KeyStore accepts: ``ROUTES`` for None, else each checked; ValueError."""
    if routes is None:
        return ROUTES
    if isinstance(routes, str | bytes) or not isinstance(routes, Iterable):
        raise ValueError("routes must be a list of route names")
    names = list(routes)
    for name in names:
        _check_route_shape(name)
    if not names:
        raise ValueError("routes must name at least one route")
    return frozenset(names)


def _check_token_info(token_info: object) -> None:
    if token_info is not None and not isinstance(token_info, TokenInfo):
        raise ValueError(
            f"token_info must be a TokenInfo or None, got a {type(token_info).__name__}"
        )


def _check_client_ip(client_ip: object) -> None:
    if client_ip is not None and not isinstance(client_ip, str):
        raise ValueError(f"client_ip must be text or None, got a {type(client_ip).__name__}")


def _prefix_bytes(client_ip: str | None) -> bytes:
    """The /24 (IPv4) or /48 (IPv6) prefix of ``client_ip`` as bytes; one value for non-addresses."""
    if client_ip is None:
        return _UNKNOWN_ADDRESS
    text = client_ip.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return _UNKNOWN_ADDRESS
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if isinstance(address, ipaddress.IPv4Address):
        return b"4:" + address.packed[:3]
    return b"6:" + address.packed[:6]


def _utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds_to_midnight(now: float) -> float:
    """Seconds from ``now`` to the next UTC midnight (Unix time has no leap seconds)."""
    return SECONDS_PER_DAY - (now % SECONDS_PER_DAY)
