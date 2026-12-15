"""The application container: one configuration, one store and one ``Net`` per process.

Everything that serves an answer (the CLI, the MCP server, the frontier worker)
builds one ``App`` and passes it around. Keeping a single ``Net`` matters: the
token buckets, the per-host rate-limit holds and the offline detector live on
that object, so the tools and the worker share the Archive's pace only when
they share the ``Net`` (brief section 5). Across processes the ``Net`` takes an
``ArchiveLock`` on ``data_root/archive.lock`` at its first Wayback request: a
second process that tries to reach the Archive at the same time gets
``ArchiveBusy`` and nothing is sent, so two processes never double the pace.

Lanes added in later milestones (the Wayback client, Common Crawl, Arquivo.pt,
the Delicious map, search, fetch, the frontier) become lazy attributes of this
class, written as ``functools.cached_property``, so a command that needs only
the store never builds the rest. A lane that holds a resource of its own (a
DuckDB connection, a thread pool) registers its clean-up with ``on_close``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import httpx

from pastsearch.config import Config, load_config
from pastsearch.net import ArchiveLock, Net
from pastsearch.store import Store

__all__ = ["ARCHIVE_LOCK_NAME", "App"]

log = logging.getLogger("pastsearch")

# The file under data_root whose lock marks the one process sending Wayback traffic.
ARCHIVE_LOCK_NAME = "archive.lock"


class App:
    """``cfg``, ``store`` and ``net``, built once and closed together.

    ``cfg`` None means ``load_config()``: the YAML file named by
    ``PASTSEARCH_CONFIG`` and the ``PASTSEARCH_*`` variables over the defaults.
    ``transport`` is handed to the ``Net`` (tests pass an ``httpx.MockTransport``).
    ``clock`` and ``sleep`` are the ``Net``'s monotonic clock and sleep, and
    ``wall_clock`` the ``Store``'s Unix-seconds clock; tests pass fakes so that
    nothing really sleeps.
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
        self.store = Store(self.cfg, clock=wall_clock)
        try:
            # One process at a time sends to the Archive (brief §5); see ArchiveLock.
            self.net = Net(
                self.cfg,
                transport=transport,
                clock=clock,
                sleep=sleep,
                archive_lock=ArchiveLock(self.cfg.data_root / ARCHIVE_LOCK_NAME),
            )
        except BaseException:
            self.store.close()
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
        """Close the lanes (newest first), then the ``Net``, then the store. Safe to call twice.

        Every clean-up runs even when an earlier one fails; the first error is
        raised once all of them have run.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            steps = [*reversed(self._closers), self.net.close, self.store.close]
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
