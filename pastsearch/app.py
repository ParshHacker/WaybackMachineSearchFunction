"""The application container: one configuration, store, exclusion ledger, manifest and ``Net``.

Everything that serves an answer (the CLI, the MCP server, the frontier worker)
builds one ``App`` and passes it around. Keeping a single ``Net`` matters: the
token buckets, the per-host rate-limit holds and the offline detector live on
that object, so the tools and the worker share the Archive's pace only when
they share the ``Net`` (brief section 5). Across processes the ``Net`` takes an
``ArchiveLock`` on ``data_root/archive.lock`` at its first Wayback request: a
second process that tries to reach the Archive at the same time gets
``ArchiveBusy`` and nothing is sent, so two processes never double the pace.

The ``Net`` is also given the store-backed daily request counters
(``StoreDailyCounter``: the Archive's ``daily_wayback_requests`` and the
lanes' ``daily_lane_requests``, per UTC day) and the store-backed saved state
(``StoreNetState``), so the daily limits hold for every path and a rate-limit
hold outlives a restart.

Two shared contracts of DESIGN section 2 are built here too, so every lane and
route sees the same ones:

``exclusions``
    The ``ExclusionLedger`` at ``cfg.ledger_path`` (invariant 4). Its feed key
    comes from ``PASTSEARCH_LEDGER_KEY`` when that is set, and from nowhere
    else. The file is created on first use. The most entries it was ever
    seen to hold is kept in the store's ``meta`` (``LEDGER_FLOOR_KEY``); a
    ledger file holding fewer (deleted, emptied, an older copy) makes every
    ledger call raise ``RuntimeError`` rather than exclude nothing.
``sources``
    The licence manifest (invariant 5), read and validated once from
    ``cfg.sources_path`` (None: the one packaged with pastsearch) and frozen,
    so no lane can change it for the others.

Two parts are built on first use, so a command that needs only the store
never builds the rest:

``wayback``
    The Wayback Machine client (``pastsearch.wayback.Wayback``) of this
    install, one per App, a ``functools.cached_property``.
``lanes(mode, names=None)``
    The plan of every search lane for a mode (``pastsearch.lanes.build``); the
    lanes are built on every call and open nothing until they search.

Both are imported inside the attribute, so ``app.py`` stays importable while a
lane module fails to import. A test may assign either on the instance
(``app.wayback = stand_in``) to replace it. A part added later that holds a
resource of its own (a DuckDB connection, a thread pool) registers its clean-up
with ``on_close``.

The token store (``keys.KeyStore``) is not built here: it belongs to the HTTP
server, which alone sees callers.

This module must never leave a resource open: whatever it opened is closed when
building fails part-way and when the app closes.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import httpx

from pastsearch.config import Config, load_config
from pastsearch.ledger import ExclusionLedger, hmac_key_from_env
from pastsearch.licences import load_sources
from pastsearch.net import DAILY_NAMES, ArchiveLock, Net
from pastsearch.store import Store

if TYPE_CHECKING:
    from pastsearch.lanes import LanePlan
    from pastsearch.wayback import Wayback

__all__ = [
    "ARCHIVE_LOCK_NAME",
    "LANE_REQUESTS_KEY",
    "LEDGER_FLOOR_KEY",
    "NET_STATE_KEY",
    "App",
    "StoreDailyCounter",
    "StoreNetState",
]

log = logging.getLogger("pastsearch")

# The file under data_root whose lock marks the one process sending Wayback traffic.
ARCHIVE_LOCK_NAME = "archive.lock"

# The store's meta key holding the most entries the exclusion ledger was ever seen to hold.
LEDGER_FLOOR_KEY = "ledger_entries"

# The store's meta key of a lane's daily request count: .format(name=..., day="YYYY-MM-DD").
LANE_REQUESTS_KEY = "lane_requests:{name}:{day}"

# The store's meta key of the Net's saved holds and Archive 429 count.
NET_STATE_KEY = "net_state"


class StoreDailyCounter:
    """The daily request counters of ``net.DAILY_NAMES``, kept in the store (a ``net.DailyCounter``).

    ``wayback`` is the store's own daily budget: ``remaining`` is
    ``store.budget_remaining()["wayback_requests"]`` and ``spend`` is
    ``store.budget_spend(wayback_requests=n)``, against
    ``cfg.daily_wayback_requests``. Every other name is a count in the store's
    ``meta`` under ``LANE_REQUESTS_KEY`` for the UTC day of ``wall_clock``,
    against ``cfg.daily_lane_requests[name]``; a new UTC day starts again at 0.
    ``remaining`` is never below 0.

    Raises ``ValueError`` for a name outside ``DAILY_NAMES`` and for an amount
    that is not a whole number of at least 0. Uses only ``Store.meta_get``,
    ``meta_set``, ``budget_spend`` and ``budget_remaining``. Thread-safe
    within one process; across processes a lane count may lose a concurrent
    spend (the Archive's own count is one database update).
    """

    def __init__(self, store: Store, cfg: Config, wall_clock: Callable[[], float]) -> None:
        self.store = store
        self.cfg = cfg
        self._wall_clock = wall_clock
        self._lock = threading.Lock()

    @staticmethod
    def _check_name(name: object) -> str:
        if not isinstance(name, str) or name not in DAILY_NAMES:
            raise ValueError(f"unknown daily counter {name!r}; expected one of {DAILY_NAMES}")
        return name

    def _key(self, name: str) -> str:
        day = datetime.fromtimestamp(self._wall_clock(), UTC).strftime("%Y-%m-%d")
        return LANE_REQUESTS_KEY.format(name=name, day=day)

    def _used(self, key: str) -> int:
        value = self.store.meta_get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            log.warning("pastsearch: an unreadable daily request count was read as 0")
            return 0
        return value

    def remaining(self, name: str) -> int:
        """Requests left today under ``name``, at least 0. ``ValueError`` for an unknown name."""
        self._check_name(name)
        if name == "wayback":
            return max(0, int(self.store.budget_remaining()["wayback_requests"]))
        limit = int(self.cfg.daily_lane_requests[name])
        with self._lock:
            used = self._used(self._key(name))
        return max(0, limit - used)

    def spend(self, name: str, n: int = 1) -> None:
        """Count ``n`` requests sent today under ``name``. ``ValueError`` for a bad name or amount."""
        self._check_name(name)
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError(f"spend: n must be a whole number of at least 0, got {n!r}")
        if name == "wayback":
            self.store.budget_spend(wayback_requests=n)
            return
        with self._lock:
            key = self._key(name)
            self.store.meta_set(key, self._used(key) + n)


class StoreNetState:
    """The ``Net``'s saved holds and Archive 429 count, in the store's ``meta`` (a ``net.NetState``).

    ``load`` gives ``store.meta_get(NET_STATE_KEY, {})`` (``{}`` when what is
    stored is not a mapping); ``save`` replaces it with a copy of ``state``.
    """

    def __init__(self, store: Store) -> None:
        self.store = store

    def load(self) -> Mapping[str, Any]:
        """The state saved last; ``{}`` when nothing (or nothing readable) was saved."""
        value = self.store.meta_get(NET_STATE_KEY, {})
        return value if isinstance(value, dict) else {}

    def save(self, state: Mapping[str, Any]) -> None:
        """Replace the saved state with ``state`` (plain JSON values)."""
        self.store.meta_set(NET_STATE_KEY, dict(state))


def _ledger_floor(store: Store) -> int:
    """The ledger entry count recorded in the store (0 when none, or when it is not a count)."""
    value = store.meta_get(LEDGER_FLOOR_KEY, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        log.warning("pastsearch: the store's record of the exclusion ledger size is unreadable")
        return 0
    return value


def _frozen_sources(sources: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Mapping[str, Any]]:
    """A read-only view of a loaded manifest: neither the table nor an entry can be changed."""
    return MappingProxyType({sid: MappingProxyType(dict(entry)) for sid, entry in sources.items()})


class App:
    """``cfg``, ``store``, ``exclusions``, ``sources`` and ``net``, built once and closed together.

    ``cfg`` None means ``load_config()``: the YAML file named by
    ``PASTSEARCH_CONFIG`` and the ``PASTSEARCH_*`` variables over the defaults.
    ``transport`` is handed to the ``Net`` (tests pass an ``httpx.MockTransport``).
    ``clock`` and ``sleep`` are the ``Net``'s monotonic clock and sleep, and
    ``wall_clock`` the Unix-seconds clock of the ``Store``, the ledger, the
    daily counters and the ``Net``'s saved holds; tests pass fakes so that
    nothing really sleeps. Both clocks are kept as ``app.clock`` and
    ``app.wall_clock`` for every module that needs the time ("today" is the
    UTC day of ``app.wall_clock()``).

    The ``Net`` is built with ``daily=StoreDailyCounter(...)``,
    ``state=StoreNetState(...)`` and ``wall_clock``, so every request spends
    from the daily limits and the holds saved by an earlier ``App`` on the
    same data root are in force again.

    The manifest is read before anything is opened: a missing file raises
    ``FileNotFoundError`` and a malformed one ``ValueError``. A ledger key in
    ``PASTSEARCH_LEDGER_KEY`` shorter than ``ledger.MIN_KEY_BYTES`` raises
    ``ValueError`` (without echoing it). Whatever was opened before a failure
    is closed again before the error propagates.
    """

    def __init__(
        self,
        cfg: Config | None = None,
        transport: httpx.BaseTransport | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg: Config = cfg if cfg is not None else load_config()
        # Monotonic seconds (pacing, timing) and Unix seconds (dates, "today").
        self.clock: Callable[[], float] = clock
        self.wall_clock: Callable[[], float] = wall_clock
        self._lock = threading.Lock()
        self._closers: list[Callable[[], object]] = []
        self._closed = False
        # The licence manifest is plain data: read it first, so a bad one opens nothing.
        self.sources: Mapping[str, Mapping[str, Any]] = _frozen_sources(
            load_sources(self.cfg.sources_path)
        )
        opened: list[Callable[[], object]] = []
        try:
            self.store = Store(self.cfg, clock=wall_clock)
            opened.append(self.store.close)
            store = self.store
            # The ledger's entry count is kept in the store too: a ledger.db that
            # was deleted or emptied then refuses to open instead of excluding nothing.
            self.exclusions = ExclusionLedger(
                self.cfg.ledger_path,
                hmac_key=hmac_key_from_env(),
                clock=wall_clock,
                min_entries=_ledger_floor(store),
                on_count=lambda count: store.meta_max(LEDGER_FLOOR_KEY, count),
            )
            opened.append(self.exclusions.close)
            # One process at a time sends to the Archive (brief §5); see ArchiveLock.
            # The daily limits and the saved holds live in the store.
            self.net = Net(
                self.cfg,
                transport=transport,
                clock=clock,
                sleep=sleep,
                archive_lock=ArchiveLock(self.cfg.data_root / ARCHIVE_LOCK_NAME),
                daily=StoreDailyCounter(store, self.cfg, wall_clock),
                state=StoreNetState(store),
                wall_clock=wall_clock,
            )
        except BaseException:
            for close in reversed(opened):
                try:
                    close()
                except Exception as exc:  # the first error is the one worth raising
                    log.debug("pastsearch: error while closing after a failed start: %r", exc)
            raise
        if self.cfg.contact_is_placeholder:
            log.warning(
                "pastsearch: the User-Agent carries no contact address (%s). Set "
                "PASTSEARCH_CONTACT, or 'contact' in the config file, before any live run.",
                self.cfg.user_agent,
            )

    # ---------------------------------------------------------------- parts

    @functools.cached_property
    def wayback(self) -> Wayback:
        """The Wayback client of this install (one per App); built on first use.

        ``Wayback(self.net, self.store, self.cfg, exclusions=self.exclusions)``:
        every request goes through this App's ``Net``. Assigning
        ``app.wayback`` replaces it for this App only.
        """
        from pastsearch.wayback import Wayback

        return Wayback(self.net, self.store, self.cfg, exclusions=self.exclusions)

    def lanes(self, mode: str, names: Sequence[str] | None = None) -> list[LanePlan]:
        """Every search lane's plan for ``mode`` (``lanes.build``; contract 5.3).

        One ``LanePlan`` per lane in ``lanes.LANE_CLASSES`` order (or ``names``
        order): ``ready`` with its lane, or ``not_enabled``/``not_ingested``
        with the reason. Raises ``ValueError`` for a bad mode or an unknown
        lane name. Sends nothing.
        """
        from pastsearch.lanes import build

        return build(self, mode, names)

    # ------------------------------------------------------------- lifecycle

    @property
    def closed(self) -> bool:
        """True once ``close`` has run."""
        with self._lock:
            return self._closed

    def on_close(self, fn: Callable[[], object]) -> None:
        """Run ``fn`` when the app closes; the last registered runs first.

        Raises ``RuntimeError`` when the app is already closed, so a lane built
        too late cannot leak its resource silently.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("the App is closed")
            self._closers.append(fn)

    def close(self) -> None:
        """Close the lanes (newest first), then the ``Net``, the ledger and the store. Safe twice.

        Every clean-up runs even when an earlier one fails; the first error is
        raised once all of them have run.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            steps = [
                *reversed(self._closers),
                self.net.close,
                self.exclusions.close,
                self.store.close,
            ]
            self._closers.clear()
        first_error: BaseException | None = None
        for step in steps:
            try:
                step()
            except Exception as exc:  # keep closing the rest
                log.debug("pastsearch: error while closing: %r", exc)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self) -> App:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
