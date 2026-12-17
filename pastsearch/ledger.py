"""The exclusion ledger: what pastsearch must never ingest, queue, serve or export.

An exclusion (a "tombstone") is a SURT prefix, an optional capture-time range,
a reason and an origin. It is checked at ingest, at the frontier queue, in
every lane before results are merged, at serving and at export (DESIGN
section 2, invariant 4). The ledger is its own SQLite file (``ledger.db``
beside the store), created on first use and kept in WAL mode, with two
insert-only tables (schema 2 in ``PRAGMA user_version``):

``entries``
    id, SURT prefix, ``from_ts`` and ``to_ts`` (ISO-8601 UTC, either may be
    NULL for an open end), reason (one of ``REASONS``), origin (free text such
    as ``"operator:cli"`` or ``"observed:cdx"``; the text before the first
    colon is its class, see ``origin_class``), ``added_at`` and ``exact``
    (1 when the entry covers its key only, not what lies under it).
``lifts``
    entry id, reason, ``added_at``. A lift reverses an entry without erasing
    it, so the history of every decision stays readable.

Prefixes match at defined boundaries only: the SURT host (up to ``)``), then
each path segment ending in ``/``, so ``com,example)/foo/`` never matches
``com,example)/foobar``. The canonicaliser (``surt.urlkey_guess``) and the
boundary test (``surt.surt_prefix_matches``) are injected, with those two as
the defaults, imported only when first used. Every key the ledger tests comes
from that canonicaliser, so a SURT prefix is put through it too when it is
added (``www`` labels and default ports dropped, query parameters sorted, and
so on): a prefix copied from another tool in another spelling still matches,
and a urlkey handed to ``is_excluded`` is tested both as given and in that
canonical form. A prefix written with the Wayback's trailing ``/*`` is read as
the folder; any other ``*`` is refused. An entry pastsearch observed itself
(``observed_vanished``, ``observed_403``) is exact: it covers that URL's key
and nothing under it.

``is_excluded`` is called for every row by every lane, so the entries are
loaded once and reloaded only when the file has changed: SQLite's
``PRAGMA data_version`` tells a connection when another one (another
instance, another process) has committed, and the ledger's own writes mark
its cache stale. Entries are bucketed by their first two SURT host labels, so
a check costs a few calls of the boundary test, not one per entry.

The partner feed (``export_hmac``) holds one line per active entry with only
HMAC-SHA256(key, prefix) and the time range. Whoever holds the key can test a
prefix for membership; without it nobody can read which prefixes are listed.
What the feed does not hide: how many lines it has, each line's time range (in
clear, so a partner can test a capture time), and which lines share one
prefix (they carry the same digest). The key comes from
``PASTSEARCH_LEDGER_KEY`` (``hmac_key_from_env``), never from a file.

A missing or empty ``ledger.db`` looks to SQLite like a new database, which
would lift every exclusion without a word. So the ledger reports its entry
count (``on_count``) to whoever keeps a floor outside the file (``App`` keeps
it in the store), and refuses to open (``RuntimeError``) when the file holds
fewer entries than that floor (``min_entries``).

This module must never:

- update or delete a row: entries and lifts are only inserted, and database
  triggers refuse anything else;
- write the HMAC key to any file, log, repr or error message;
- let an unknown, unreadable or partly known capture time escape an
  exclusion: an unknown time matches every range, and a time known only to
  the year or month is covered when any part of that period is;
- claim to mirror the Internet Archive's own exclusions. It holds only what
  the operator was told about or what pastsearch observed itself (a CDX 403,
  or an empty CDX answer for a capture held before). The Archive publishes no
  exclusion feed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from os import PathLike
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pastsearch.config import LEDGER_KEY_ENV, MODES
from pastsearch.util import (
    ARCHIVE_HOSTS,
    DateLike,
    host_matches,
    parse_date,
    to_iso,
    unwrap_archive_url,
)

log = logging.getLogger("pastsearch")

__all__ = [
    "MIN_KEY_BYTES",
    "OBSERVED_ORIGIN",
    "ORIGIN_CLASSES",
    "REASONS",
    "ExclusionLedger",
    "LedgerEntry",
    "hmac_key_from_env",
    "hmac_prefix",
    "origin_class",
    "row_url_and_time",
]

# Why an entry exists. "observed_403" and "observed_vanished" are added by
# observe_cdx; the others by the operator.
REASONS: tuple[str, ...] = (
    "owner_request",
    "legal",
    "robots",
    "observed_403",
    "observed_vanished",
    "personal_withdrawn",
    "operator",
)

# Where entries came from, as freshness() counts them. An origin's class is the
# text before its first colon when that is one of these, else "other", so the
# free-text detail (which may name a person) never leaves the ledger.
ORIGIN_CLASSES: tuple[str, ...] = ("operator", "observed", "archive", "partner", "other")

# The origin of every entry observe_cdx adds.
OBSERVED_ORIGIN = "observed:cdx"

# The shortest HMAC key accepted, in bytes.
MIN_KEY_BYTES = 16

# A last check stamped further than this in the future is not trusted (the
# store treats cache rows the same way after the clock steps back).
_FUTURE_SLACK_SECONDS = 60.0
_DAY_SECONDS = 86400.0
_MAX_ORIGIN_CHARS = 500
_SCHEMA_VERSION = 2  # 2: entries.exact

# Reasons whose entries cover their key only (observe_cdx): one capture that
# vanished says nothing about the rest of the site or folder, and a 403 is also
# what a firewall, a captive portal or a rate limiter answers, so one 403 for a
# home page must not exclude (and purge) the whole host.
_EXACT_REASONS = frozenset({"observed_vanished", "observed_403"})

# A SURT key or prefix: host labels (with commas, a port, an IP) then ")".
_SURT_RE = re.compile(r"^[a-z0-9_.:\-\[\],]+\)", re.IGNORECASE)
# A SURT host prefix that covers every subdomain: "com,example,".
_SURT_DOMAIN_RE = re.compile(r"^[a-z0-9_\-]+(?:,[a-z0-9_\-]+)*,$", re.IGNORECASE)
_PORT_RE = re.compile(r":[0-9]*$")
_WHITESPACE_RE = re.compile(r"\s")
_IPV4_RE = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}")
# The path of a Wayback (or Arquivo.pt) replay link in any form the archive
# accepts: /web/<ts>/URL with a timestamp of 1 to 14 digits, a calendar star
# (/web/2009*/, /web/*/) or flags (id_), no timestamp at all (/web/URL), and
# /save/URL. The replayed URL may lack its scheme or be percent-encoded. Read
# only on an archive host, so an ordinary path elsewhere is never taken for a
# replay.
_ARCHIVE_REPLAY_RE = re.compile(
    r"^/(?:(?:web|wayback|noFrame/replay)(?>(?:/(?:[0-9]{1,14}\*?|\*)[a-z_]*)?)|save(?:/_embed)?)"
    r"/+(?P<rest>[^/?#].*)$",
    re.IGNORECASE,
)
_ENCODED_SCHEME_RE = re.compile(r"^https?%3a", re.IGNORECASE)
_SCHEME_SLASHES_RE = re.compile(r"^(https?):/*", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\t\r\n]")
# How many replay layers are unwrapped before a link counts as excluded: one
# that is still a replay after this many cannot be shown to be outside every
# exclusion.
_MAX_REPLAY_LAYERS = 32
# The key _keys_for gives a replay nested too deep to read: it matches every entry.
_TOO_DEEP_KEY = "\x00replay-nested-too-deep"
# A well-formed urlkey that no real prefix covers, used to ask the matcher
# whether it can read a new prefix at all.
_PROBE_KEY = "invalid,probe)/"

KeyFn = Callable[[str], str]
PrefixFn = Callable[[str, str], bool]
TraceFn = Callable[[str], object]
CountFn = Callable[[int], object]

_SCHEMA: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS entries ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " prefix TEXT NOT NULL,"
    " from_ts TEXT,"
    " to_ts TEXT,"
    " reason TEXT NOT NULL CHECK (reason IN ("
    + ", ".join(f"'{reason}'" for reason in REASONS)
    + ")),"
    " origin TEXT NOT NULL DEFAULT '',"
    " added_at TEXT NOT NULL,"
    " exact INTEGER NOT NULL DEFAULT 0 CHECK (exact IN (0, 1)))",
    "CREATE TABLE IF NOT EXISTS lifts ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " entry_id INTEGER NOT NULL REFERENCES entries(id),"
    " reason TEXT NOT NULL,"
    " added_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS lifts_entry ON lifts(entry_id)",
    *(
        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
        "BEGIN SELECT RAISE(ABORT, 'the exclusion ledger is append-only'); END"
        for table in ("entries", "lifts")
        for verb in ("UPDATE", "DELETE")
    ),
)


# ----------------------------------------------------------------- small helpers


def _default_key_fn(url: str) -> str:
    """``surt.urlkey_guess``, imported on first use (surt.py may arrive after this module)."""
    from pastsearch.surt import urlkey_guess

    return urlkey_guess(url)


def _default_prefix_fn(prefix: str, urlkey: str) -> bool:
    """``surt.surt_prefix_matches``, imported on first use."""
    from pastsearch.surt import surt_prefix_matches

    return surt_prefix_matches(prefix, urlkey)


def _key_bytes(key: object) -> bytes:
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not isinstance(key, (bytes, bytearray)):
        raise ValueError("the ledger key must be bytes or text")
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"the ledger key is too short (at least {MIN_KEY_BYTES} bytes)")
    return bytes(key)


def hmac_prefix(key: bytes | str, prefix: str) -> str:
    """HMAC-SHA256 of a SURT prefix under ``key``, as 64 hex digits.

    The prefix is stripped and lower-cased first. The ledger stores (and
    signs) prefixes in the canonical form of its keys, so a partner holding
    the key gets the feed's digest for a prefix written that way
    (``com,example)/foo/``, not ``com,example,www:80)/foo/``). A key shorter than
    ``MIN_KEY_BYTES`` or an empty prefix raises ``ValueError``.
    """
    secret = _key_bytes(key)
    if not isinstance(prefix, str) or not prefix.strip():
        raise ValueError("prefix must be non-empty text")
    message = prefix.strip().lower().encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def hmac_key_from_env(environ: Mapping[str, str] | None = None) -> bytes | None:
    """The feed key from ``PASTSEARCH_LEDGER_KEY`` (``os.environ`` by default); None when unset.

    An empty value counts as unset. A key shorter than ``MIN_KEY_BYTES`` raises
    ``ValueError`` (without echoing it).
    """
    value = (os.environ if environ is None else environ).get(LEDGER_KEY_ENV, "")
    if not value:
        return None
    return _key_bytes(value)


def origin_class(origin: str) -> str:
    """The class of an origin: the text before its first colon if in ``ORIGIN_CLASSES``, else "other"."""
    if not isinstance(origin, str):
        return "other"
    head = origin.split(":", 1)[0].strip().lower()
    return head if head in ORIGIN_CLASSES else "other"


def row_url_and_time(row: object) -> tuple[object, object]:
    """The default row key of ``ExclusionLedger.filter``: ``(url, capture time)`` of a row.

    A mapping is read for ``url`` (else ``original``, as in a CDX row) and
    ``capture_ts`` (else ``timestamp``); any other object for the same names
    as attributes. Missing values come back as None.
    """

    def get(name: str) -> object:
        if isinstance(row, Mapping):
            return row.get(name)
        return getattr(row, name, None)

    url = get("url")
    if url is None:
        url = get("original")
    when = get("capture_ts")
    if when is None:
        when = get("timestamp")
    return url, when


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _range(from_ts: DateLike, to_ts: DateLike) -> tuple[datetime | None, datetime | None]:
    """The inclusive range of an entry: the start of ``from_ts``'s period, the end of ``to_ts``'s."""
    low = high = None
    if not _blank(from_ts):
        low = parse_date(from_ts)
        if low is None:
            raise ValueError(f"from_ts is not a readable date: {from_ts!r}")
        low = low.replace(microsecond=0)
    if not _blank(to_ts):
        high = parse_date(to_ts, end=True)
        if high is None:
            raise ValueError(f"to_ts is not a readable date: {to_ts!r}")
        if (high.hour, high.minute, high.second, high.microsecond) == (0, 0, 0, 0):
            # Midnight is what a date-only bound looks like once parsed: the whole day.
            high = high.replace(hour=23, minute=59, second=59)
        high = high.replace(microsecond=0)
    if low is not None and high is not None and low > high:
        raise ValueError("from_ts is after to_ts")
    return low, high


def _capture_span(ts: object) -> tuple[datetime | None, datetime | None]:
    """The first and last second a capture time may stand for; ``(None, None)`` when unknown.

    A full timestamp gives one second twice; ``"2009"`` gives the whole year
    and ``"2009-07"`` the whole month, because a capture known only that far
    may lie anywhere in it (the same weakest reading ``dating`` takes).
    """
    if ts is None:
        return None, None
    start = parse_date(ts)  # type: ignore[arg-type]
    end = parse_date(ts, end=True)  # type: ignore[arg-type]
    if start is None or end is None:
        return None, None
    return start.replace(microsecond=0), end.replace(microsecond=0)


def _host_bucket(host: str) -> str | None:
    """The first two SURT labels of a host (``com,example``), or the whole host when it has no comma."""
    host = _PORT_RE.sub("", host)
    if "," not in host:
        return host or None
    labels = host.split(",")
    if not labels[0] or not labels[1]:
        return None
    return f"{labels[0]},{labels[1]}"


def _key_bucket(key: str) -> str | None:
    host, paren, _ = key.partition(")")
    return _host_bucket(host) if paren else None


def _prefix_bucket(prefix: str) -> str | None:
    """Where an entry is filed; None means "check it against every key"."""
    host, paren, _ = prefix.partition(")")
    if paren:
        return _host_bucket(host)
    labels = prefix[:-1].split(",") if prefix.endswith(",") else []
    if len(labels) >= 2 and labels[0] and labels[1]:
        return f"{labels[0]},{labels[1]}"
    return None


def _unwrap_once(url: str) -> str | None:
    """One step of ``_unwrap_replay``: the next address inside ``url``, or None when it is no replay."""
    try:
        original = unwrap_archive_url(url)
    except (IndexError, ValueError):
        original = url
    if original != url:
        return original
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if not host_matches(parts.hostname or "", ARCHIVE_HOSTS):
        return None
    path = "/" + url.partition(parts.netloc)[2].lstrip("/")
    found = _ARCHIVE_REPLAY_RE.match(path)
    if found is None:
        return None
    rest = found["rest"]
    if _ENCODED_SCHEME_RE.match(rest):
        rest = unquote(rest)
    if _SCHEME_SLASHES_RE.match(rest):
        return _SCHEME_SLASHES_RE.sub(lambda m: m.group(1).lower() + "://", rest, count=1)
    return "http://" + rest


def _unwrap_replay(url: str) -> str | None:
    """The page a replay link replays, through every layer; None when nested too deep to read.

    ``util.unwrap_archive_url`` reads the replay forms that carry a 4 to 14
    digit timestamp and the replayed URL's scheme. On one of
    ``util.ARCHIVE_HOSTS`` every other form the Wayback Machine accepts is read
    too: no timestamp (``/web/http://...``), a short one (``/web/2/...``), a
    calendar star (``/web/2009*/...``, ``/web/*/...``), ``/save/...``, a
    replayed URL without its scheme (read as ``http://``) or percent-encoded
    (``http%3A%2F%2F...``), and repeated slashes. Tabs, CR and LF are removed
    first, as browsers do. A replay of a replay is unwrapped until the address
    stops changing; one still a replay after ``_MAX_REPLAY_LAYERS`` steps gives
    None. Anything else comes back unchanged.
    """
    current = _CONTROL_CHARS_RE.sub("", url)
    for _ in range(_MAX_REPLAY_LAYERS):
        step = _unwrap_once(current)
        if step is None or step == current:
            return current
        current = step
    return None


def _strip_folder_star(text: str) -> str:
    """A prefix or URL with the Wayback's "everything under" star read; ValueError for any other star.

    ``example.com/private/*`` and ``com,example)/private/*`` mean the folder
    and all below it, which a prefix ending in ``/`` already says, so the star
    is dropped. A star anywhere else in the host or path (``*.example.com``,
    ``/private*``) has no boundary the matcher can test: stored as a literal
    character it would match nothing, so it is refused. A star in the query
    is an ordinary character.
    """
    head, mark, query = text.partition("?")
    if "*" not in head:
        return text
    if not mark and head.endswith("/*") and head.count("*") == 1:
        return head[:-1]
    raise ValueError(
        f"{text[:200]!r} holds a '*', which a prefix cannot match; for a folder and all "
        "below it write com,example)/private/ or http://example.com/private/ without the star, "
        "and for every subdomain write com,example,"
    )


def _surt_host_and_port(host_part: str) -> tuple[str, str]:
    """``(host name as a dotted name, ":port" or "")`` of the part of a SURT before ``)``.

    ``com,example,www:8080`` gives ``("www.example.com", ":8080")``; empty
    labels (Heritrix writes ``com,example,www,``) are dropped; an IP address
    or a bracketed IPv6 address is kept as it is.
    """
    if host_part.startswith("["):
        close = host_part.find("]")
        if close == -1:
            return host_part, ""
        return host_part[: close + 1], host_part[close + 1 :]
    name, colon, port = host_part.partition(":")
    labels = [label for label in name.split(",") if label]
    return ".".join(reversed(labels)), colon + port


# ---------------------------------------------------------------------- entries


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """One exclusion as stored: prefix, inclusive ISO-8601 range (None = open), reason, origin.

    ``lifted`` is True once a lift reverses it. ``exact`` is True when the
    entry covers its key only (``observed_vanished``), not the keys under it.
    ``covers(when)`` says whether a capture time falls in the range, and
    ``overlaps(start, end)`` whether any part of a period does; an unknown
    time (None) is always covered.
    """

    id: int
    prefix: str
    from_ts: str | None
    to_ts: str | None
    reason: str
    origin: str
    added_at: str
    lifted: bool = False
    low: datetime | None = field(default=None, repr=False, compare=False)
    high: datetime | None = field(default=None, repr=False, compare=False)
    exact: bool = False

    def covers(self, when: datetime | None) -> bool:
        """True when ``when`` (UTC, whole seconds) is inside the range, or is None."""
        return self.overlaps(when, when)

    def overlaps(self, start: datetime | None, end: datetime | None) -> bool:
        """True when the period ``start``..``end`` (inclusive) meets the range; None means unknown.

        A capture time known only to the year (``"2009"``) is the whole year:
        it is covered when any second of it is, because the capture may have
        been made in that second. An unknown start or end is always covered.
        """
        if start is None or end is None:
            return True
        return (self.low is None or end >= self.low) and (self.high is None or start <= self.high)


@dataclass(frozen=True)
class _Snapshot:
    """Everything is_excluded, version and freshness need, read in one transaction."""

    entries: tuple[LedgerEntry, ...]
    active: tuple[LedgerEntry, ...]
    buckets: Mapping[str, tuple[LedgerEntry, ...]]
    unbucketed: tuple[LedgerEntry, ...]
    version: str
    newest_added_at: str | None


def _build_snapshot(entry_rows: list[sqlite3.Row], lift_rows: list[sqlite3.Row]) -> _Snapshot:
    lifted = {int(row["entry_id"]) for row in lift_rows}
    entries = tuple(
        LedgerEntry(
            id=int(row["id"]),
            prefix=row["prefix"],
            from_ts=row["from_ts"],
            to_ts=row["to_ts"],
            reason=row["reason"],
            origin=row["origin"],
            added_at=row["added_at"],
            lifted=int(row["id"]) in lifted,
            low=parse_date(row["from_ts"]) if row["from_ts"] else None,
            high=parse_date(row["to_ts"]) if row["to_ts"] else None,
            exact=bool(row["exact"]),
        )
        for row in entry_rows
    )
    active = tuple(entry for entry in entries if not entry.lifted)
    buckets: dict[str, list[LedgerEntry]] = {}
    unbucketed: list[LedgerEntry] = []
    for entry in active:
        bucket = _prefix_bucket(entry.prefix)
        if bucket is None:
            unbucketed.append(entry)
        else:
            buckets.setdefault(bucket, []).append(entry)
    stamps = [row["added_at"] for row in entry_rows] + [row["added_at"] for row in lift_rows]
    newest = max(stamps) if stamps else None
    last_entry = int(entry_rows[-1]["id"]) if entry_rows else 0
    last_lift = int(lift_rows[-1]["id"]) if lift_rows else 0
    basis = (
        f"entries={len(entry_rows)}:{last_entry}|lifts={len(lift_rows)}:{last_lift}|newest={newest}"
    )
    return _Snapshot(
        entries=entries,
        active=active,
        buckets={name: tuple(group) for name, group in buckets.items()},
        unbucketed=tuple(unbucketed),
        version=hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16],
        newest_added_at=newest,
    )


def _signer(key: bytes) -> Callable[[str], str]:
    """A function that signs prefixes; the key lives only in its closure (not in vars())."""

    def sign(prefix: str) -> str:
        return hmac_prefix(key, prefix)

    return sign


# ----------------------------------------------------------------------- ledger


class ExclusionLedger:
    """The append-only exclusion and tombstone ledger. See the module docstring.

    ``path`` is the SQLite file (created with its folder on first use).
    ``hmac_key`` (bytes or text, at least ``MIN_KEY_BYTES``) is needed only by
    ``export_hmac``; pass ``hmac_key_from_env()``. ``clock`` returns Unix
    seconds and stamps ``added_at`` and the age of checks. ``key_fn(url) ->
    urlkey`` and ``prefix_fn(prefix, urlkey) -> bool`` default to
    ``surt.urlkey_guess`` and ``surt.surt_prefix_matches``. ``trace``, when
    given, receives every SQL statement the ledger runs (for audits and tests).

    ``min_entries`` (a whole number, default 0) is the number of entries the
    file is known to have held: when the file is opened (on first use) with
    fewer, because it was deleted, emptied or replaced by an older copy, every
    method raises ``RuntimeError`` instead of answering "not excluded".
    ``on_count``, when given, is called with the number of entries once the
    file is opened and after every write, so the caller can keep that floor
    somewhere other than this file (``App`` keeps it in the store); an
    exception it raises is logged, never raised, because the write it reports
    is already committed.

    One instance may be shared by many threads. Bad arguments raise
    ``ValueError``; a closed ledger raises ``RuntimeError``.
    """

    def __init__(
        self,
        path: str | PathLike[str],
        hmac_key: bytes | str | None = None,
        clock: Callable[[], float] = time.time,
        key_fn: KeyFn | None = None,
        prefix_fn: PrefixFn | None = None,
        *,
        trace: TraceFn | None = None,
        min_entries: int = 0,
        on_count: CountFn | None = None,
    ) -> None:
        if not isinstance(path, (str, PathLike)):
            raise ValueError(f"path must be a str or a path, got {type(path).__name__}")
        for name, value in (("clock", clock), ("key_fn", key_fn), ("prefix_fn", prefix_fn)):
            if value is not None and not callable(value):
                raise ValueError(f"{name} must be callable")
        if trace is not None and not callable(trace):
            raise ValueError("trace must be callable or None")
        if on_count is not None and not callable(on_count):
            raise ValueError("on_count must be callable or None")
        if isinstance(min_entries, bool) or not isinstance(min_entries, int) or min_entries < 0:
            raise ValueError("min_entries must be a whole number of at least 0")
        if clock is None:
            raise ValueError("clock must be callable")
        self.path = Path(path)
        self._sign = None if hmac_key is None else _signer(_key_bytes(hmac_key))
        self._clock = clock
        self._key_fn: KeyFn = key_fn or _default_key_fn
        self._prefix_fn: PrefixFn = prefix_fn or _default_prefix_fn
        self._trace = trace
        self._min_entries = min_entries
        self._on_count = on_count
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._snap: _Snapshot | None = None
        self._data_version: int | None = None
        self._stale = True
        self._pending_count: int | None = None  # for on_count, reported outside the lock

    def __repr__(self) -> str:
        return f"ExclusionLedger({str(self.path)!r})"

    @property
    def has_key(self) -> bool:
        """True when an HMAC key was given, so ``export_hmac`` can run."""
        return self._sign is not None

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Close the database connection. Safe to call twice."""
        with self._lock:
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> ExclusionLedger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -------------------------------------------------------------- plumbing

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("the exclusion ledger is closed")
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None
        )
        try:
            conn.row_factory = sqlite3.Row
            if self._trace is not None:
                conn.set_trace_callback(self._trace)
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")  # writes are rare; never lose one
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if found > _SCHEMA_VERSION:
                    raise RuntimeError(f"{self.path} was written by a newer pastsearch")
                for statement in _SCHEMA:
                    conn.execute(statement)
                columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(entries)")}
                if "exact" not in columns:
                    # Schema 1 to 2. Old entries keep the prefix reach they had (fail closed).
                    conn.execute(
                        "ALTER TABLE entries ADD COLUMN "
                        "exact INTEGER NOT NULL DEFAULT 0 CHECK (exact IN (0, 1))"
                    )
                if found < _SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                held = self._count(conn)
                if held < self._min_entries:
                    raise RuntimeError(
                        f"the exclusion ledger {self.path} holds fewer entries ({held}) than "
                        f"it was known to hold ({self._min_entries}): it was deleted, emptied or "
                        "replaced by an older copy. Restore it from a backup; nothing is served "
                        "until then, because a lost exclusion would be served as allowed."
                    )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._pending_count = held
        return conn

    @staticmethod
    def _count(conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT count(*) FROM entries").fetchone()[0])

    def _report_count(self) -> None:
        """Hand a pending entry count to ``on_count``; its failure is logged, never raised.

        Called only after the ledger's lock is released: ``on_count`` may take
        the store's lock, and the store calls this ledger while holding its own
        (``Store.purge``), so holding both here could deadlock.
        """
        with self._lock:
            count, self._pending_count = self._pending_count, None
        if count is None or self._on_count is None:
            return
        try:
            self._on_count(count)
        except Exception as exc:
            log.warning("pastsearch: could not record the exclusion ledger's entry count: %r", exc)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction (BEGIN IMMEDIATE); the cache is stale afterwards."""
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                count = self._count(conn)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                self._stale = True
            conn.execute("COMMIT")
            self._pending_count = count
        self._report_count()

    def _snapshot(self) -> _Snapshot:
        """The loaded entries, reloaded first if this or any other connection has written."""
        with self._lock:
            conn = self._connection()
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
            if self._snap is None or self._stale or data_version != self._data_version:
                conn.execute("BEGIN")
                try:
                    entry_rows = conn.execute(
                        "SELECT id, prefix, from_ts, to_ts, reason, origin, added_at, exact "
                        "FROM entries ORDER BY id"
                    ).fetchall()
                    lift_rows = conn.execute(
                        "SELECT id, entry_id, added_at FROM lifts ORDER BY id"
                    ).fetchall()
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
                self._snap = _build_snapshot(entry_rows, lift_rows)
                self._data_version = data_version
                self._stale = False
            snap = self._snap
        self._report_count()
        return snap

    def _now_iso(self) -> str:
        now = datetime.fromtimestamp(self._clock(), UTC)
        return f"{now:%Y-%m-%dT%H:%M:%S}Z"

    # ---------------------------------------------------------------- keys

    def _url_key(self, url: str) -> str:
        """The lower-case key of a URL, or '' when the canonicaliser finds no usable host."""
        try:
            key = self._key_fn(url)
        except ValueError:
            return ""
        return key.strip().lower() if isinstance(key, str) else ""

    def _keys_for(self, url_or_urlkey: object) -> tuple[str, ...]:
        """The SURT keys to test for a URL or urlkey.

        A urlkey (text that starts with a SURT host and ``)``, whatever its
        query holds) gives itself as typed and its canonical form, the form
        stored prefixes take (``com,example,www:80)//a`` is also tested as
        ``com,example)/a``). A URL gives its key and its replay's.
        """
        if not isinstance(url_or_urlkey, str) or not url_or_urlkey.strip():
            raise ValueError("expected a non-empty URL or urlkey")
        text = url_or_urlkey.strip()
        if not text.startswith("//") and _SURT_RE.match(text):
            given = text.lower()
            try:
                canonical = self._canonical_prefix(given)
            except ValueError:
                canonical = ""
            return tuple(dict.fromkeys(key for key in (given, canonical) if key))
        keys = [self._url_key(text)]
        original = _unwrap_replay(text)
        if original is None:
            return (_TOO_DEEP_KEY,)
        if original != text:
            keys.append(self._url_key(original))
        found = tuple(dict.fromkeys(key for key in keys if key))
        if not found:
            raise ValueError(f"{text[:200]!r} has no usable host")
        return found

    def _canonical_prefix(self, text: str) -> str:
        """A SURT prefix put through the canonicaliser the keys come from (``key_fn``).

        Every key the ledger tests is ``key_fn(url)``, which drops ``www``
        labels and default ports, sorts the query and so on. A prefix spelled
        another way (copied from a Heritrix SURT, say) would be stored, counted
        and exported, yet never match anything. So the host is read back into
        a URL (``http://``, so ``:80`` is the default port), keyed, and the key
        is stored, keeping the operator's own spelling of the two forms the
        matcher reads alike: a bare ``host)`` stays bare, and a path written
        with a trailing ``/`` keeps it. A domain prefix (``com,example,``) is
        kept as it is, but one the canonicaliser would spell differently (a
        trailing ``www`` label) raises ``ValueError``, and so does a host
        written with dots (``example.com)/``) unless it is an IPv4 address,
        because a SURT host is written in reverse with commas. A prefix whose
        part after ``)`` does not start with ``/`` is left for the matcher to
        refuse.
        """
        host_part, paren, rest = text.partition(")")
        if not paren:  # a domain: every host under it
            host, port = _surt_host_and_port(text)
            if port or not host:
                raise ValueError(f"not a domain prefix: {text[:200]!r}")
            spelled = self._url_key(f"http://{host}/").partition(")")[0]
            if spelled != text[:-1]:
                raise ValueError(
                    f"the domain prefix {text[:200]!r} would never match: the canonicaliser "
                    f"keys that host as {spelled!r} (a leading www label is dropped from every "
                    "key); write the prefix without it"
                )
            return text
        if rest and not rest.startswith("/"):
            return text  # not a prefix form: the matcher refuses it below
        host, port = _surt_host_and_port(host_part)
        name = host_part.partition(":")[0]
        if "." in name and not name.startswith("[") and not _IPV4_RE.fullmatch(name):
            raise ValueError(
                f"the prefix {text[:200]!r} writes its host with dots; a SURT host is written "
                "in reverse with commas (com,example)/...), or give the URL instead"
            )
        key = self._url_key(f"http://{host}{port}{rest or '/'}") if host else ""
        if not key:
            raise ValueError(f"the prefix {text[:200]!r} names no host the canonicaliser can key")
        key_host, _, key_rest = key.partition(")")
        if not rest:
            return f"{key_host})"  # "com,example)": that host, as written
        if rest.endswith("/") and not key_rest.endswith("/") and "?" not in key_rest:
            key += "/"  # the folder as written; the matcher reads /foo and /foo/ alike
        return key

    def _prefix_of(self, prefix_or_url: object) -> str:
        """The stored form of a prefix: a SURT prefix in canonical form, or a URL's key."""
        if not isinstance(prefix_or_url, str) or not prefix_or_url.strip():
            raise ValueError("prefix must be a non-empty SURT prefix or URL")
        text = _strip_folder_star(prefix_or_url.strip())
        prefix = ""
        if not text.startswith("//"):
            if _SURT_RE.match(text) or _SURT_DOMAIN_RE.match(text):
                if _WHITESPACE_RE.search(text):
                    raise ValueError("a SURT prefix cannot contain spaces")
                prefix = self._canonical_prefix(text.lower())
        if not prefix:
            original = _unwrap_replay(text)
            if original is None:
                raise ValueError(f"{text[:200]!r} is a replay nested too deep to read")
            prefix = self._url_key(original)
            if not prefix:
                raise ValueError(f"{text[:200]!r} has no usable host")
        # Ask the matcher once now, so a prefix it cannot read never reaches is_excluded.
        try:
            self._prefix_fn(prefix, _PROBE_KEY)
        except ValueError as exc:
            raise ValueError(f"the boundary matcher refuses the prefix {prefix!r}: {exc}") from None
        return prefix

    def _matches(self, snap: _Snapshot, keys: tuple[str, ...], ts: object) -> bool:
        if _TOO_DEEP_KEY in keys:
            # A replay nested too deep cannot be shown to be outside any entry in force.
            return bool(snap.active)
        span: tuple[datetime | None, datetime | None] = (None, None)
        span_read = False
        for key in keys:
            bucket = _key_bucket(key)
            if bucket is None:
                candidates: Iterable[LedgerEntry] = snap.active
            else:
                candidates = (*snap.unbucketed, *snap.buckets.get(bucket, ()))
            for entry in candidates:
                if entry.exact:
                    if key.rstrip("/") != entry.prefix.rstrip("/"):
                        continue
                elif not self._prefix_fn(entry.prefix, key):
                    continue
                if entry.low is None and entry.high is None:
                    return True
                if not span_read:
                    span = _capture_span(ts)
                    span_read = True
                if entry.overlaps(*span):
                    return True
        return False

    # ---------------------------------------------------------------- writes

    def add(
        self,
        prefix_or_url: str,
        from_ts: DateLike = None,
        to_ts: DateLike = None,
        reason: str = "operator",
        origin: str = "",
    ) -> int:
        """Record an exclusion and return its id.

        ``prefix_or_url`` is a SURT prefix (``com,example)/foo/``, or
        ``com,example,`` for every subdomain), or a URL, which is turned into
        its key (a replay link is read as the page it replays, with or without
        the replayed URL's scheme). A SURT prefix is stored in the canonical
        form of the keys (``com,example,www:80)/Foo/`` is stored as
        ``com,example)/foo/``), so it matches the URLs it was written for; a
        domain prefix ending in a ``www`` label, or a host written with dots,
        is refused. A trailing ``/*`` (the Wayback's "everything under") is
        read as the folder; any other ``*`` in the host or path is refused,
        because stored as a character it would match nothing. ``from_ts`` and
        ``to_ts`` bound the capture times it covers, inclusively: the start of
        ``from_ts``'s period and the end of ``to_ts``'s (``to_ts="2009"`` runs
        to 2009-12-31T23:59:59Z); None leaves that end open. ``reason`` is one
        of ``REASONS``; ``origin`` is free text whose part before the first
        colon is its class (``origin_class``). Bad input raises ``ValueError``
        and writes nothing.
        """
        if reason not in REASONS:
            raise ValueError(f"reason must be one of {', '.join(REASONS)}, got {reason!r}")
        if not isinstance(origin, str):
            raise ValueError("origin must be text")
        origin = origin.strip()
        if len(origin) > _MAX_ORIGIN_CHARS:
            raise ValueError(f"origin is longer than {_MAX_ORIGIN_CHARS} characters")
        prefix = self._prefix_of(prefix_or_url)
        low, high = _range(from_ts, to_ts)
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO entries(prefix, from_ts, to_ts, reason, origin, added_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (prefix, to_iso(low), to_iso(high), reason, origin, self._now_iso()),
            )
            return int(cursor.lastrowid or 0)

    def lift(self, entry_id: int, reason: str) -> None:
        """Reverse entry ``entry_id`` from now on; the entry itself stays in the ledger.

        ``reason`` is non-empty free text. An id that is not a positive whole
        number, an unknown id, or an entry already lifted raises ``ValueError``.
        """
        if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id < 1:
            raise ValueError("entry id must be a positive whole number")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("a lift needs a reason")
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM entries WHERE id = ?", (entry_id,)).fetchone() is None:
                raise ValueError(f"there is no entry {entry_id}")
            if conn.execute("SELECT 1 FROM lifts WHERE entry_id = ?", (entry_id,)).fetchone():
                raise ValueError(f"entry {entry_id} is already lifted")
            conn.execute(
                "INSERT INTO lifts(entry_id, reason, added_at) VALUES (?, ?, ?)",
                (entry_id, reason.strip(), self._now_iso()),
            )

    def observe_cdx(
        self,
        url: str,
        status: int,
        rows: Iterable[object] | None,
        *,
        held: Iterable[object] = (),
    ) -> int | None:
        """Record what a CDX answer for ``url`` shows about exclusion; the entry id, or None.

        A 403 adds an ``observed_403`` entry. A 2xx answer with no rows, for a
        URL whose captures pastsearch held before (``held``: their timestamps,
        only those inside the range the query covered), adds an
        ``observed_vanished`` entry. Both are exact: they cover that URL's key
        only, never the rest of the folder or host (one capture that vanished
        says nothing about its neighbours, and a 403 may come from a firewall
        or a rate limiter rather than an exclusion). Both last for all time and have
        the origin ``OBSERVED_ORIGIN``. While such an entry is in force, a
        repeat observation returns its id instead of adding another. Any other
        answer adds nothing. A status that is not an int in 100..599 or a URL
        without a host raises ``ValueError``.
        """
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise ValueError(f"status must be an HTTP status code, got {status!r}")
        prefix = self._prefix_of(url)
        if status == 403:
            reason = "observed_403"
        elif (
            200 <= status < 300
            and not any(True for _ in (rows or ()))
            and any(True for _ in (held or ()))
        ):
            reason = "observed_vanished"
        else:
            return None
        exact = 1 if reason in _EXACT_REASONS else 0
        with self._write() as conn:
            existing = conn.execute(
                "SELECT e.id FROM entries AS e WHERE e.prefix = ? AND e.reason = ? "
                "AND e.from_ts IS NULL AND e.to_ts IS NULL AND e.exact = ? "
                "AND NOT EXISTS (SELECT 1 FROM lifts AS l WHERE l.entry_id = e.id) "
                "ORDER BY e.id LIMIT 1",
                (prefix, reason, exact),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cursor = conn.execute(
                "INSERT INTO entries(prefix, from_ts, to_ts, reason, origin, added_at, exact) "
                "VALUES (?, NULL, NULL, ?, ?, ?, ?)",
                (prefix, reason, OBSERVED_ORIGIN, self._now_iso(), exact),
            )
            return int(cursor.lastrowid or 0)

    # ----------------------------------------------------------------- reads

    def is_excluded(self, url_or_urlkey: str, ts: DateLike = None) -> bool:
        """True when an unlifted entry covers this URL (or urlkey) at capture time ``ts``.

        An entry covers it when its prefix matches the key at a boundary
        (``prefix_fn``), or equals it for an exact entry, and ``ts`` falls in
        its range. ``ts`` None, or a value that is not a readable date, matches
        any range; a ``ts`` known only to the year or month (``"2009"``) is
        covered when any part of that period is. A replay link, in any form
        the Wayback Machine accepts (see ``_unwrap_replay``), is checked as
        itself and as the page it replays; one nested too deep to read counts
        as excluded while any entry is in force. A urlkey is checked as given
        and in the canonical form of the stored prefixes. Text that is neither
        a urlkey nor a URL with a host raises ``ValueError``.
        """
        keys = self._keys_for(url_or_urlkey)
        return self._matches(self._snapshot(), keys, ts)

    def filter[Row](
        self,
        rows: Iterable[Row],
        key: Callable[[Row], tuple[object, object]] | None = None,
    ) -> list[Row]:
        """The rows that are not excluded, in their order.

        ``key(row)`` gives ``(url, capture_ts)``; the default is
        ``row_url_and_time``. A row whose URL is missing or has no usable host
        is dropped too, because it cannot be shown to be outside every
        exclusion. A single mapping or string passed as ``rows``, or a key that
        does not return a pair, raises ``ValueError``.
        """
        if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Iterable):
            raise ValueError("rows must be an iterable of rows, not a single row or a string")
        extract = key or row_url_and_time
        snap = self._snapshot()
        kept: list[Row] = []
        for row in rows:
            pair = extract(row)
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError("the key function must return a (url, capture_ts) pair")
            url, when = pair
            try:
                keys = self._keys_for(url)
            except ValueError:
                continue
            if not self._matches(snap, keys, when):
                kept.append(row)
        return kept

    def entries(self, include_lifted: bool = True) -> list[LedgerEntry]:
        """Every entry in id order (``include_lifted=False``: only those in force)."""
        snap = self._snapshot()
        return list(snap.entries if include_lifted else snap.active)

    def needs_recheck(
        self, record: Mapping[str, Any] | object, mode: str, recheck_days: int = 30
    ) -> bool:
        """True when a stored quote must be re-checked against the Archive before it is shown.

        Only in ``"shared"`` mode, and only when its last check is older than
        ``recheck_days`` days by this ledger's clock. The last check is
        ``record["checked_at"]``, else the time it was stored (``added_at``,
        then ``stored_at``); a mapping or an object with those attributes.
        A record with no readable time, or one stamped more than a minute in
        the future, needs a re-check. ``"local"`` mode never does. A bad mode,
        a ``recheck_days`` that is not a positive whole number, or a None
        record raises ``ValueError``.
        """
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
        if isinstance(recheck_days, bool) or not isinstance(recheck_days, int) or recheck_days < 1:
            raise ValueError("recheck_days must be a positive whole number of days")
        if record is None:
            raise ValueError("record must be a mapping or an object, not None")
        if mode == "local":
            return False
        last: datetime | None = None
        for name in ("checked_at", "added_at", "stored_at"):
            value = record.get(name) if isinstance(record, Mapping) else getattr(record, name, None)
            if value is not None:
                last = parse_date(value)
                if last is not None:
                    break
        if last is None:
            return True
        age = self._clock() - last.timestamp()
        if age < -_FUTURE_SLACK_SECONDS:
            return True
        return age > recheck_days * _DAY_SECONDS

    def version(self) -> str:
        """An opaque 16-hex-digit tag that changes whenever an entry or a lift is added.

        It is derived from the stored rows (counts, the latest ids and the
        newest ``added_at``), so every instance on the same file agrees, and
        reading never changes it.
        """
        return self._snapshot().version

    def freshness(self) -> dict[str, Any]:
        """How current the ledger is, for coverage blocks and manifests.

        Keys: ``version``; ``newest_added_at`` (the last entry or lift, ISO-8601
        UTC, None when empty); ``entries``, ``active`` and ``lifted`` (counts);
        ``by_reason`` (active entries per reason, every reason present) and
        ``by_origin`` (active entries per origin class, every class present).
        Origin details never appear.
        """
        snap = self._snapshot()
        reasons = Counter(entry.reason for entry in snap.active)
        origins = Counter(origin_class(entry.origin) for entry in snap.active)
        return {
            "version": snap.version,
            "newest_added_at": snap.newest_added_at,
            "entries": len(snap.entries),
            "active": len(snap.active),
            "lifted": len(snap.entries) - len(snap.active),
            "by_reason": {reason: reasons.get(reason, 0) for reason in REASONS},
            "by_origin": {name: origins.get(name, 0) for name in ORIGIN_CLASSES},
        }

    # ----------------------------------------------------------- export, purge

    def export_hmac(self, path: str | PathLike[str]) -> int:
        """Write the partner feed to ``path`` and return the number of lines.

        One JSON line per distinct active (prefix, range): ``prefix_hmac``
        (``hmac_prefix(key, prefix)`` of the stored, canonical prefix, as
        ``entries()`` shows it), ``from_ts`` and ``to_ts`` (ISO-8601 or null),
        sorted, so the order says nothing about when entries were added. An
        exact entry is written like any other, so a partner reads it as a
        prefix (wider, never narrower). Without the key nobody can tell which
        prefixes are listed, but the number of lines, the ranges (in clear)
        and which lines share a prefix (the same digest) are visible to anyone
        holding the file. The file is replaced atomically. Without a key this
        raises ``ValueError`` and writes nothing; the key itself is never
        written.
        """
        if self._sign is None:
            raise ValueError(
                f"export_hmac needs the ledger key; set {LEDGER_KEY_ENV} and pass it as hmac_key"
            )
        if not isinstance(path, (str, PathLike)):
            raise ValueError(f"path must be a str or a path, got {type(path).__name__}")
        sign = self._sign
        lines = sorted(
            {
                json.dumps(
                    {
                        "prefix_hmac": sign(entry.prefix),
                        "from_ts": entry.from_ts,
                        "to_ts": entry.to_ts,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                for entry in self._snapshot().active
            }
        )
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as out:
                out.write("".join(line + "\n" for line in lines))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_name, target)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise
        return len(lines)

    def purge(self, store: object) -> dict[str, Any]:
        """Remove everything excluded from a store; the store's report plus ``ledger_version``.

        Calls ``store.purge(match)``, where ``match(url, capture_ts) -> bool``
        is this ledger's ``is_excluded``, except that a URL with no usable host
        gives False (a deletion needs a positive match). A store without a
        callable ``purge``, or one whose report is not a mapping, raises
        ``ValueError``.
        """
        purge = getattr(store, "purge", None)
        if not callable(purge):
            raise ValueError("the store has no purge(match) method")
        # Open (and report the entry count) now, not from inside the store's transaction.
        self._snapshot()

        def match(url: str, capture_ts: DateLike = None) -> bool:
            try:
                return self.is_excluded(url, capture_ts)
            except ValueError:
                return False

        report = purge(match)
        if not isinstance(report, Mapping):
            raise ValueError("store.purge must return a mapping report")
        return {**report, "ledger_version": self.version()}
