"""The application container: one configuration, store, exclusion ledger, manifest and ``Net``.

Everything that serves an answer (the CLI, the MCP server, the frontier worker)
builds one ``App`` and passes it around. Keeping a single ``Net`` matters: the
token buckets, the per-host rate-limit holds and the offline detector live on
that object, so the tools and the worker share the Archive's pace only when
they share the ``Net`` (brief section 5). Across processes the ``Net`` takes an
``ArchiveLock`` on ``data_root/archive.lock`` at its first Wayback request: a
second process that tries to reach the Archive at the same time gets
``ArchiveBusy`` and nothing is sent, so two processes never double the pace.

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

Lanes added in later milestones (the Wayback client, Common Crawl, Arquivo.pt,
the Delicious map, search, fetch, the frontier) become lazy attributes of this
class, written as ``functools.cached_property``, so a command that needs only
the store never builds the rest. A lane that holds a resource of its own (a
DuckDB connection, a thread pool) registers its clean-up with ``on_close``.

The token store (``keys.KeyStore``) is not built here: it belongs to the HTTP
server, which alone sees callers.

This module must never leave a resource open: whatever it opened is closed when
building fails part-way and when the app closes.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

import httpx

from pastsearch.config import Config, load_config
from pastsearch.ledger import ExclusionLedger, hmac_key_from_env
from pastsearch.licences import load_sources
from pastsearch.net import ArchiveLock, Net
from pastsearch.store import Store

__all__ = ["ARCHIVE_LOCK_NAME", "LEDGER_FLOOR_KEY", "App"]

log = logging.getLogger("pastsearch")

# The file under data_root whose lock marks the one process sending Wayback traffic.
ARCHIVE_LOCK_NAME = "archive.lock"

# The store's meta key holding the most entries the exclusion ledger was ever seen to hold.
LEDGER_FLOOR_KEY = "ledger_entries"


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
    ``wall_clock`` the Unix-seconds clock of the ``Store`` and the ledger;
    tests pass fakes so that nothing really sleeps.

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
            self.net = Net(
                self.cfg,
                transport=transport,
                clock=clock,
                sleep=sleep,
                archive_lock=ArchiveLock(self.cfg.data_root / ARCHIVE_LOCK_NAME),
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
