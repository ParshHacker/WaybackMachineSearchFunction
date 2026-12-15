"""The local store: one SQLite file and one gzipped WARC file per source per day.

Everything pastsearch ever fetched ends up here, so that it is searchable
offline and never fetched twice (brief section 7).

SQLite (``cfg.db_path``)
    ``pages`` (one row per distinct payload digest) with an FTS5 index over
    title and text, ``captures`` (other URLs and times at which a stored
    payload was seen), ``links`` (outlinks and blogroll links of each page),
    ``cdx_cache`` (remote answers with their fetch time), ``queue`` (the
    snowball frontier), ``budget`` (the worker's daily spend, per UTC day) and
    ``host_fetches`` (fetch attempts per host and UTC day) and ``meta`` (small
    JSON values such as the last worker run).

WARC (``cfg.warc_root / <source> / YYYY / MM / DD.warc.gz``)
    One ``response`` record per stored page, each its own gzip member, so a
    record can be read from its byte offset alone and pywb can index the files
    directly (``wb-manager add <coll> <file>``). The day is the UTC day of
    writing; ``WARC-Date`` is the time of the original capture, which for a
    page fetched from the Wayback Machine is years before the day of writing.
    Provenance rides in custom headers: ``X-Pastsearch-Question`` (the question
    that caused the fetch), ``X-Pastsearch-Source`` (the lane the bytes came
    from) and ``X-Pastsearch-Origin-Replay-URL`` (the archive's own replay link).
    The payload is stored decoded, so ``Content-Encoding``,
    ``Transfer-Encoding`` and ``Content-Length`` are dropped from the stored
    HTTP headers. A new day file starts with a ``warcinfo`` record.

Concurrency
    One ``Store`` may be shared by many threads: every operation holds one
    re-entrant lock. Several processes (the server and the worker) may share
    the files: every write runs in a ``BEGIN IMMEDIATE`` transaction, and the
    WARC append happens inside it, so the SQLite write lock is also the lock
    that keeps two appends to a day file from interleaving. If the database
    write fails after the append, the day file is cut back to its old length
    before the lock is released. The committed length of each day file is kept
    in ``meta`` in the same transaction, and every append first cuts the file
    back to it, so a record torn by a kill or a power cut (or written and never
    committed) never stays between two good ones.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from http import HTTPStatus
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from warcio.archiveiterator import ArchiveIterator
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch import __version__
from pastsearch.config import Config
from pastsearch.models import Page, date_basis_for
from pastsearch.util import end_of_day, host_of, parse_date, sha1_b32, to_iso, to_ts14, url_key

__all__ = [
    "ARCHIVE_SOURCES",
    "LINK_KINDS",
    "QUEUE_STATES",
    "Store",
    "fts_query",
    "read_warc_record_at",
]

QUEUE_STATES: tuple[str, ...] = ("queued", "done", "alive", "failed", "skipped")
LINK_KINDS: tuple[str, ...] = ("outlink", "blogroll")

SCHEMA_VERSION = 2  # 2: the captures and host_fetches tables

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    url_key TEXT NOT NULL,
    host TEXT NOT NULL,
    title TEXT,
    text TEXT NOT NULL DEFAULT '',
    capture_ts TEXT,
    dateline TEXT,
    date_basis TEXT NOT NULL DEFAULT 'unknown',
    digest TEXT UNIQUE,
    source TEXT NOT NULL,
    warc_path TEXT,
    warc_offset INTEGER,
    question TEXT,
    added_at TEXT NOT NULL,
    depth INTEGER DEFAULT 0,
    seeded INTEGER DEFAULT 0,
    useful REAL,
    origin_replay_url TEXT
);
CREATE INDEX IF NOT EXISTS pages_url_key ON pages(url_key);
CREATE INDEX IF NOT EXISTS pages_host_added ON pages(host, added_at);
CREATE INDEX IF NOT EXISTS pages_unseeded ON pages(seeded, id);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    title, text,
    content='pages', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS pages_fts_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_fts_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
        VALUES ('delete', old.id, old.title, old.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_fts_au AFTER UPDATE OF title, text ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
        VALUES ('delete', old.id, old.title, old.text);
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;

CREATE TABLE IF NOT EXISTS links (
    page_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    kind TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS links_unique ON links(page_id, kind, url);

CREATE TABLE IF NOT EXISTS cdx_cache (
    query_key TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,
    json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue (
    url TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    reason TEXT,
    score REAL NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    when_ts TEXT,
    question TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS queue_next ON queue(state, score DESC, added_at);

CREATE TABLE IF NOT EXISTS budget (
    day TEXT PRIMARY KEY,
    cdx_rows INTEGER NOT NULL DEFAULT 0,
    fetches INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Other sightings of a stored payload: the same bytes at another URL or capture
-- time. The page row keeps the body (and its one WARC record); these rows keep
-- the evidence that the bytes also existed there and then.
CREATE TABLE IF NOT EXISTS captures (
    page_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    url_key TEXT NOT NULL,
    capture_ts TEXT,
    source TEXT NOT NULL,
    origin_replay_url TEXT,
    question TEXT,
    added_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS captures_unique
    ON captures(page_id, url_key, coalesce(capture_ts, ''));
CREATE INDEX IF NOT EXISTS captures_url_key ON captures(url_key);

-- Fetch attempts per host and UTC day, whatever came of them (per_host_daily_cap).
CREATE TABLE IF NOT EXISTS host_fetches (
    day TEXT NOT NULL,
    host TEXT NOT NULL,
    fetches INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, host)
);
"""

# Columns of a page row that become a Page.
_PAGE_COLUMNS = (
    "p.id, p.url, p.host, p.title, p.capture_ts, p.dateline, p.date_basis, p.digest, "
    "p.source, p.warc_path, p.origin_replay_url"
)

# The earliest known capture of a page's bytes: its own, or an earlier sighting.
_SIGHTED = "(SELECT min(c.capture_ts) FROM captures c WHERE c.page_id = p.id)"
_EARLIEST_CAPTURE = f"coalesce(min(p.capture_ts, {_SIGHTED}), p.capture_ts, {_SIGHTED})"

# The date a page "speaks for": its dateline, else its earliest capture. A
# date-only dateline (10 characters) is padded to the same 20-character ISO
# form as the capture timestamps, so plain text comparison orders them correctly.
_EFFECTIVE_DATE = (
    f"substr(coalesce(nullif(p.dateline, ''), {_EARLIEST_CAPTURE}) || 'T00:00:00Z', 1, 20)"
)

# Sources whose bytes are an archive's capture: their capture time is a fact
# from the archive and is never filled in with "now".
ARCHIVE_SOURCES = frozenset({"wayback", "commoncrawl", "arquivo"})

# Meta key of the committed length of one WARC day file.
_WARC_END_KEY = "warc_end:"

# HTTP headers that describe the transfer, not the payload. The stored payload
# is decoded, so keeping them would make the record lie about its own bytes.
_DROP_HTTP_HEADERS = frozenset({"content-encoding", "transfer-encoding", "content-length"})

_TOKEN_RE = re.compile(r"\w+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DATE_ONLY_RE = re.compile(r"^[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?$|^[0-9]{6}(?:[0-9]{2})?$")
_MAX_QUERY_TOKENS = 64
_CACHE_CLOCK_SKEW = 60.0  # seconds a cache row may seem to come from the future
_MAX_HEADER_CHARS = 2000
_SNIPPET_TOKENS = 32
_SNIPPET_FALLBACK_CHARS = 240


# ------------------------------------------------------------------ helpers


def fts_query(text: str | None) -> str:
    """An FTS5 MATCH expression for free text: each word quoted, joined with OR.

    Only runs of word characters survive, each one inside double quotes, so
    quotes, parentheses, ``*``, ``:``, ``^`` and the words AND, OR, NOT and NEAR
    are all plain search terms and can never make FTS5 raise. Duplicates are
    dropped and at most 64 words are kept. '' when there is no word at all.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for token in _TOKEN_RE.findall(text or ""):
        word = token.lower()
        if word in seen:
            continue
        seen.add(word)
        tokens.append(f'"{word}"')
        if len(tokens) >= _MAX_QUERY_TOKENS:
            break
    return " OR ".join(tokens)


def _one_line(value: object, limit: int = _MAX_HEADER_CHARS) -> str:
    """Text safe for one header line: control characters become spaces, then trimmed."""
    if value is None:
        return ""
    return _CONTROL_RE.sub(" ", str(value)).strip()[:limit]


def _norm_digest(value: str | None) -> str | None:
    """A digest in the bare upper-case base32 form of the CDX; a ``sha1:`` prefix is dropped."""
    if value is None:
        return None
    text = value.strip()
    if text.lower().startswith("sha1:"):
        text = text[5:]
    return text.upper() or None


def _norm_dateline(value: object) -> str | None:
    """``YYYY-MM-DD`` for a date-only value, ISO-8601 with a Z for an instant, None if unreadable."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    when = parse_date(value)  # type: ignore[arg-type]
    if when is None:
        return None
    date_only = (isinstance(value, date) and not isinstance(value, datetime)) or (
        isinstance(value, str) and _DATE_ONLY_RE.match(value.strip()) is not None
    )
    if date_only:
        return f"{when.year:04d}-{when.month:02d}-{when.day:02d}"
    return to_iso(when)


def _day_text(day: object, now: datetime) -> str:
    """The UTC day ``YYYY-MM-DD`` that ``day`` names (``now`` when None); ValueError if unreadable."""
    when = now if day is None else parse_date(day)  # type: ignore[arg-type]
    if when is None:
        raise ValueError(f"not a day: {day!r}")
    return f"{when.year:04d}-{when.month:02d}-{when.day:02d}"


def _window(date_from: object, date_to: object) -> tuple[bool, str | None, str | None]:
    """(usable, low, high) as ISO text, both ends inclusive, as in ``util.in_window``.

    A blank bound is open. The upper bound is the end of the period it names,
    and an upper bound at exactly midnight means the whole of that day. A bound
    that is present but unreadable makes the window unusable (it matches nothing).
    """
    low = high = None
    if date_from is not None and not (isinstance(date_from, str) and not date_from.strip()):
        start = parse_date(date_from)  # type: ignore[arg-type]
        if start is None:
            return False, None, None
        low = to_iso(start)
    if date_to is not None and not (isinstance(date_to, str) and not date_to.strip()):
        stop = parse_date(date_to, end=True)  # type: ignore[arg-type]
        if stop is None:
            return False, None, None
        if (stop.hour, stop.minute, stop.second, stop.microsecond) == (0, 0, 0, 0):
            stop = end_of_day(stop)
        high = to_iso(stop)
    return True, low, high


def _http_header_list(
    headers: Iterable[tuple[str, str]] | Mapping[str, str] | None,
) -> list[tuple[str, str]]:
    if headers is None:
        return []
    pairs = headers.items() if isinstance(headers, Mapping) else headers
    out: list[tuple[str, str]] = []
    for name, value in pairs:
        name_text = _one_line(name, 200)
        if not name_text or name_text.lower() in _DROP_HTTP_HEADERS:
            continue
        out.append((name_text, _one_line(value, 8000)))
    return out


def _status_line(status: int) -> str:
    try:
        phrase = HTTPStatus(int(status)).phrase
    except ValueError:
        phrase = "Unknown"
    return f"{int(status)} {phrase}"


def read_warc_record_at(path: str | os.PathLike[str], offset: int) -> dict[str, Any]:
    """The WARC (or ARC) record that starts at byte ``offset`` of the file at ``path``.

    Returns ``dict(warc_headers, status, http_headers, body)``: the record
    headers as a dict, the HTTP status (0 when the record carries no HTTP
    response), the HTTP headers as a list of pairs and the payload with any
    transfer or content encoding removed. ValueError when no record starts there.
    """
    if offset < 0:
        raise ValueError(f"negative WARC offset: {offset}")
    with open(path, "rb") as handle:
        handle.seek(offset)
        iterator = ArchiveIterator(handle)
        record = next(iter(iterator), None)
        if record is None:
            raise ValueError(f"no WARC record at offset {offset} of {path}")
        status = 0
        http_headers: list[tuple[str, str]] = []
        if record.http_headers is not None:
            http_headers = [(str(k), str(v)) for k, v in record.http_headers.headers]
            try:
                status = int(record.http_headers.get_statuscode() or 0)
            except (TypeError, ValueError):
                status = 0
        body = record.content_stream().read()
        warc_headers = {str(k): str(v) for k, v in record.rec_headers.headers}
    return {
        "warc_headers": warc_headers,
        "status": status,
        "http_headers": http_headers,
        "body": body,
    }


def _last_good_end(path: Path) -> int:
    """The byte offset just past the last WARC record that reads in full (0 when none does).

    Used once for a day file whose committed length is not on record (a store
    written before that was kept): a torn record at the tail is left out.
    """
    end = 0
    try:
        with open(path, "rb") as handle:
            iterator = ArchiveIterator(handle)
            for _record in iterator:
                iterator.read_to_end()
                end = iterator.get_record_offset() + iterator.get_record_length()
    except Exception:  # a torn or foreign tail: keep what read in full before it
        pass
    return end


@dataclass
class _Sighting:
    """One capture of a stored payload: where and when those bytes were seen."""

    url: str
    capture_ts: str | None
    source: str
    replay_url: str | None


def _warc_bytes(root: Path) -> int:
    """The size of every ``*.warc.gz`` under ``root``, following symlinked folders.

    A source folder moved to another disk and linked back must still count
    (``Path.rglob`` does not descend into symlinked folders). Each real folder
    is visited once, so a link loop ends.
    """
    total = 0
    visited: set[tuple[int, int]] = set()
    for folder, dirs, files in os.walk(root, followlinks=True):
        try:
            info = os.stat(folder)
        except OSError:
            dirs[:] = []
            continue
        ident = (info.st_dev, info.st_ino)
        if ident in visited:
            dirs[:] = []
            continue
        visited.add(ident)
        for name in files:
            if name.endswith(".warc.gz"):
                try:
                    total += os.stat(os.path.join(folder, name)).st_size
                except OSError:
                    continue
    return total


def _earliest(row: sqlite3.Row, sightings: list[_Sighting]) -> _Sighting | None:
    """The sighting older than the row's own capture, if there is one (the oldest such)."""
    best: _Sighting | None = None
    best_ts = row["capture_ts"]
    for seen in sightings:
        if seen.capture_ts and (best_ts is None or seen.capture_ts < best_ts):
            best, best_ts = seen, seen.capture_ts
    return best


@dataclass
class _Append:
    """Where one WARC append went, so it can be undone if the database write fails."""

    path: Path
    start: int  # the file's length before the append
    rel: str  # posix path relative to warc_root
    offset: int  # byte offset of the response record's gzip member


# --------------------------------------------------------------------- store


class Store:
    """The SQLite store and the WARC files. See the module docstring.

    ``clock`` returns Unix seconds; it decides the UTC day (WARC day files,
    budgets, ``host_fetches_today``), ``added_at`` and the age of cache rows.
    Tests pass a fake one.
    """

    def __init__(self, cfg: Config, *, clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        cfg.data_root.mkdir(parents=True, exist_ok=True)
        cfg.warc_root.mkdir(parents=True, exist_ok=True)
        cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(cfg.db_path), timeout=30.0, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                (json.dumps(SCHEMA_VERSION),),
            )

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Close the database. Safe to call twice."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -------------------------------------------------------------- plumbing

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), UTC)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction (BEGIN IMMEDIATE); a nested use joins the outer one."""
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def _replay_url(self, row: sqlite3.Row) -> str | None:
        """The local pywb link for a page with a WARC record, else the archive's own link."""
        if self.cfg.pywb_url and row["warc_path"]:
            ts = to_ts14(row["capture_ts"]) if row["capture_ts"] else None
            stamp = f"{ts}/" if ts else ""
            return f"{self.cfg.pywb_url}/{self.cfg.pywb_collection}/{stamp}{row['url']}"
        return row["origin_replay_url"]

    def _page(
        self,
        row: sqlite3.Row,
        snippet: str | None = None,
        relevance: float | None = None,
        sighting: _Sighting | None = None,
    ) -> Page:
        """A Page from a row; with a sighting, as that capture of the same bytes."""
        if sighting is None:
            url, host, source = row["url"], row["host"], row["source"]
            capture, replay = row["capture_ts"], self._replay_url(row)
        else:
            url, source, capture = sighting.url, sighting.source, sighting.capture_ts
            host = host_of(url) or row["host"]
            replay = sighting.replay_url or self._replay_url(row)
        return Page(
            url=url,
            host=host,
            title=row["title"],
            snippet=snippet,
            source=source,
            capture_ts=capture,
            dateline=row["dateline"],
            date_basis=row["date_basis"],
            replay_url=replay,
            digest=row["digest"],
            relevance=relevance,
        )

    def _sightings(self, page_ids: Iterable[int]) -> dict[int, list[_Sighting]]:
        """The other captures recorded for these pages, by page id."""
        ids = sorted({int(i) for i in page_ids})
        out: dict[int, list[_Sighting]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for r in self._query(
                "SELECT page_id, url, capture_ts, source, origin_replay_url FROM captures "
                f"WHERE page_id IN ({marks})",
                chunk,
            ):
                out.setdefault(int(r["page_id"]), []).append(
                    _Sighting(r["url"], r["capture_ts"], r["source"], r["origin_replay_url"])
                )
        return out

    # ----------------------------------------------------------------- pages

    def has_digest(self, digest: str | None) -> bool:
        """True when the body with this payload digest is already stored (``sha1:`` prefix allowed).

        Only a page whose bytes are in a WARC record counts: a text-only row that
        carries an archive's digest (a search snippet) must not stop the fetch
        of the body itself.
        """
        key = _norm_digest(digest)
        if not key:
            return False
        return bool(
            self._query("SELECT 1 FROM pages WHERE digest = ? AND warc_path IS NOT NULL", (key,))
        )

    def find_capture(self, url: str, capture_ts: object = None) -> Page | None:
        """The stored capture of ``url`` (matched on ``url_key``).

        Every capture counts, including the sightings of a payload first stored
        under another URL or time. With ``capture_ts``, the capture nearest to
        that time; otherwise, or when it is unreadable, the newest. Pages
        without a capture time come last.
        """
        key = url_key(url)
        if not key:
            return None
        candidates: list[tuple[sqlite3.Row, _Sighting | None, str | None]] = [
            (row, None, row["capture_ts"])
            for row in self._query(
                f"SELECT {_PAGE_COLUMNS} FROM pages p WHERE p.url_key = ?", (key,)
            )
        ]
        for row in self._query(
            f"SELECT {_PAGE_COLUMNS}, c.url AS s_url, c.capture_ts AS s_capture, "
            "c.source AS s_source, c.origin_replay_url AS s_replay "
            "FROM captures c JOIN pages p ON p.id = c.page_id WHERE c.url_key = ?",
            (key,),
        ):
            seen = _Sighting(row["s_url"], row["s_capture"], row["s_source"], row["s_replay"])
            candidates.append((row, seen, row["s_capture"]))
        if not candidates:
            return None
        target = parse_date(capture_ts) if capture_ts is not None else None  # type: ignore[arg-type]

        if target is not None:

            def distance(item: tuple[sqlite3.Row, _Sighting | None, str | None]) -> tuple:
                at = parse_date(item[2]) if item[2] else None
                gap = math.inf if at is None else abs((at - target).total_seconds())
                return gap, item[1] is not None, -int(item[0]["id"])

            row, seen, _ = min(candidates, key=distance)
        else:

            def recency(item: tuple[sqlite3.Row, _Sighting | None, str | None]) -> tuple:
                at = item[2]
                return (1 if at else 0), (at or ""), item[1] is None, int(item[0]["id"])

            row, seen, _ = max(candidates, key=recency)
        return self._page(row, sighting=seen)

    def add_page(
        self,
        page: Page,
        text: str,
        *,
        raw: bytes | None = None,
        http_status: int = 200,
        http_headers: list[tuple[str, str]] | None = None,
        outlinks: Iterable[str] = (),
        blogroll: Iterable[str] = (),
        question: str | None = None,
        depth: int = 0,
        useful: float | None = None,
    ) -> tuple[int, bool]:
        """Store a page; returns ``(page id, created)``.

        ``page.digest`` None means the SHA-1 (base32) of ``raw``. A text-only
        page (no ``raw``) with no digest is stored with none: two such pages
        are the same only when their URL and text are.

        When the payload is already stored this returns ``(existing id, False)``
        and writes no WARC record, no page row and no links; if this call names
        another URL or capture time for the same bytes, that sighting is
        recorded (``find_capture`` and the search window then know it). One
        exception: when the stored row has text only and this call brings the
        body (``raw``), the row is completed with it and its WARC record, and
        ``created`` is True.

        With ``raw``, one ``response`` record is appended to today's day file
        for ``page.source``. Its ``WARC-Date`` is ``page.capture_ts``. A live
        (or local) page with ``raw`` and no capture time was captured now and
        is stored so; for an archive source (``ARCHIVE_SOURCES``) a missing or
        unreadable capture time is a ``ValueError``. ``capture_ts`` is kept as
        ISO-8601 (``YYYY-MM-DDTHH:MM:SSZ``) and the dateline as ``YYYY-MM-DD``
        (or ISO-8601 when it carries a time); an unreadable dateline, or one
        later than the capture's day, is dropped. A ``date_basis`` of
        ``unknown``, or one whose date is missing, is worked out again.
        """
        now = self._now()
        body_text = text or ""
        digest = _norm_digest(page.digest) or (sha1_b32(raw) if raw is not None else None)
        capture = to_iso(page.capture_ts) if page.capture_ts else None  # type: ignore[arg-type]
        if raw is not None and capture is None:
            if page.source in ARCHIVE_SOURCES:
                raise ValueError(
                    f"add_page: a {page.source} capture needs a readable capture_ts, "
                    f"got {page.capture_ts!r}"
                )
            capture = to_iso(now)
        dateline = _norm_dateline(page.dateline)
        if dateline and capture:
            # A page cannot have been written after the day it was captured.
            written, bound = parse_date(dateline), end_of_day(capture)
            if written is not None and bound is not None and written > bound:
                dateline = None
        basis = page.date_basis
        if (
            basis == "unknown"
            or (basis == "dateline" and not dateline)
            or (basis == "capture" and not capture)
        ):
            basis = date_basis_for(dateline, capture)
        asked = _one_line(question) or None
        host = host_of(page.url) or (page.host or "").strip().lower()
        key = url_key(page.url)
        added_at = to_iso(now)
        depth_value = int(depth)
        useful_value = None if useful is None else float(useful)

        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            appended: _Append | None = None
            try:
                if digest is not None:
                    existing = conn.execute(
                        "SELECT id, url, url_key, capture_ts, source, origin_replay_url, "
                        "warc_path FROM pages WHERE digest = ?",
                        (digest,),
                    ).fetchone()
                else:
                    existing = conn.execute(
                        "SELECT id, url, url_key, capture_ts, source, origin_replay_url, "
                        "warc_path FROM pages WHERE url_key = ? AND digest IS NULL AND text = ?",
                        (key, body_text),
                    ).fetchone()
                upgrade = existing is not None and raw is not None and existing["warc_path"] is None
                if existing is not None and not upgrade:
                    self._record_sighting(
                        conn, existing, page.url, key, capture, page.source, page.replay_url,
                        asked, added_at,
                    )  # fmt: skip
                    result = (int(existing["id"]), False)
                else:
                    if raw is not None:
                        appended = self._append_warc(
                            conn,
                            page=page,
                            raw=raw,
                            capture=capture or to_iso(now) or "",
                            http_status=http_status,
                            http_headers=http_headers,
                            question=asked,
                            now=now,
                        )
                    values = (
                        page.url,
                        key,
                        host,
                        page.title,
                        body_text,
                        capture,
                        dateline,
                        basis,
                        digest,
                        page.source,
                        appended.rel if appended else None,
                        appended.offset if appended else None,
                        asked,
                    )
                    if upgrade:
                        assert existing is not None
                        page_id = int(existing["id"])
                        conn.execute(
                            "UPDATE pages SET url = ?, url_key = ?, host = ?, "
                            "title = coalesce(?, title), text = ?, capture_ts = ?, dateline = ?, "
                            "date_basis = ?, digest = ?, source = ?, warc_path = ?, "
                            "warc_offset = ?, question = coalesce(question, ?), "
                            "origin_replay_url = coalesce(?, origin_replay_url) WHERE id = ?",
                            (*values, page.replay_url, page_id),
                        )
                        # The text-only row's own address and time stay on record.
                        self._record_sighting(
                            conn, {"id": page_id, "url_key": key, "capture_ts": capture},
                            existing["url"], existing["url_key"], existing["capture_ts"],
                            existing["source"], existing["origin_replay_url"], None, added_at,
                        )  # fmt: skip
                    else:
                        cursor = conn.execute(
                            "INSERT INTO pages(url, url_key, host, title, text, capture_ts, "
                            "dateline, date_basis, digest, source, warc_path, warc_offset, "
                            "question, added_at, depth, seeded, useful, origin_replay_url) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                            (*values, added_at, depth_value, useful_value, page.replay_url),
                        )
                        page_id = int(cursor.lastrowid or 0)
                    self._insert_links(conn, page_id, outlinks, "outlink")
                    self._insert_links(conn, page_id, blogroll, "blogroll")
                    result = (page_id, True)
            except BaseException:
                # Cut the day file back while BEGIN IMMEDIATE still holds the write
                # lock: after ROLLBACK another process could append behind us.
                if appended is not None:
                    self._undo_append(appended)
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            self._commit(conn, appended)
        return result

    def _commit(self, conn: sqlite3.Connection, appended: _Append | None) -> None:
        """COMMIT; the append is undone only when the commit certainly did not happen.

        An exception that arrives after COMMIT returned (a KeyboardInterrupt
        delivered between bytecodes) leaves a committed row, whose WARC record
        must stay.
        """
        try:
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:  # the COMMIT itself failed: nothing was committed
                if appended is not None:
                    self._undo_append(appended)
                conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _record_sighting(
        conn: sqlite3.Connection,
        existing: Mapping[str, Any] | sqlite3.Row,
        url: str,
        key: str,
        capture: str | None,
        source: str,
        replay_url: str | None,
        question: str | None,
        added_at: str | None,
    ) -> None:
        """Note that a stored payload was also seen at ``url`` and ``capture``."""
        if not key or (key == existing["url_key"] and capture == existing["capture_ts"]):
            return  # the row's own capture
        conn.execute(
            "INSERT OR IGNORE INTO captures(page_id, url, url_key, capture_ts, source, "
            "origin_replay_url, question, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(existing["id"]), url, key, capture, source, replay_url, question, added_at),
        )

    def _insert_links(
        self, conn: sqlite3.Connection, page_id: int, urls: Iterable[str], kind: str
    ) -> None:
        rows = [
            (page_id, url.strip(), kind) for url in urls if isinstance(url, str) and url.strip()
        ]
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO links(page_id, url, kind) VALUES (?, ?, ?)", rows
            )

    def _committed_end(self, conn: sqlite3.Connection, rel: str, path: Path) -> int | None:
        """The committed length of a day file, or None for a file with nothing committed."""
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (_WARC_END_KEY + rel,)
        ).fetchone()
        if row is not None:
            try:
                return int(json.loads(row["value"]))
            except (TypeError, ValueError):
                pass
        try:
            size = path.stat().st_size
        except OSError:
            return None
        return _last_good_end(path) if size else None

    def _append_warc(
        self,
        conn: sqlite3.Connection,
        *,
        page: Page,
        raw: bytes,
        capture: str,
        http_status: int,
        http_headers: list[tuple[str, str]] | None,
        question: str | None,
        now: datetime,
    ) -> _Append:
        """Append one response record (its own gzip member) to today's day file for the source.

        Must run inside the write transaction: that lock is what keeps two
        processes from appending to the same file at once. The file is first
        cut back to its committed length (kept in ``meta`` in the same
        transaction), so a record torn by a crash or a kill, or written but
        never committed, never sits between two good ones.
        """
        rel = PurePosixPath(
            page.source, f"{now.year:04d}", f"{now.month:02d}", f"{now.day:02d}.warc.gz"
        )
        path = self.cfg.warc_root.joinpath(*rel.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        committed = self._committed_end(conn, str(rel), path)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size > (committed or 0):
            os.truncate(path, committed or 0)

        buffer = BytesIO()
        writer = WARCWriter(buffer, gzip=True)
        with open(path, "ab") as handle:
            handle.seek(0, os.SEEK_END)
            start = handle.tell()
            if start == 0:
                info = writer.create_warcinfo_record(
                    str(rel),
                    {
                        "software": f"pastsearch/{__version__}",
                        "format": "WARC File Format 1.0",
                        "description": (
                            "Pages stored by pastsearch. WARC-Date is the time of the original "
                            "capture; X-Pastsearch-Source names where the bytes were fetched from."
                        ),
                    },
                )
                info.rec_headers.replace_header("WARC-Date", to_iso(now) or "")
                writer.write_record(info)
            offset = start + buffer.tell()

            warc_headers: dict[str, str] = {
                "WARC-Date": capture,
                "X-Pastsearch-Source": page.source,
            }
            if question:
                warc_headers["X-Pastsearch-Question"] = question
            origin = _one_line(page.replay_url)
            if origin:
                warc_headers["X-Pastsearch-Origin-Replay-URL"] = origin
            record = writer.create_warc_record(
                _one_line(page.url, 8000),
                "response",
                payload=BytesIO(raw),
                length=len(raw),
                http_headers=StatusAndHeaders(
                    _status_line(http_status),
                    _http_header_list(http_headers),
                    protocol="HTTP/1.1",
                ),
                warc_headers_dict=warc_headers,
            )
            writer.write_record(record)

            appended = _Append(path=path, start=start, rel=str(rel), offset=offset)
            try:
                handle.write(buffer.getvalue())
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                self._undo_append(appended)
                raise
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            (_WARC_END_KEY + str(rel), json.dumps(start + len(buffer.getvalue()))),
        )
        return appended

    @staticmethod
    def _undo_append(appended: _Append) -> None:
        """Cut the day file back to its length before a failed append (remove it if it was new)."""
        try:
            if appended.start == 0:
                appended.path.unlink(missing_ok=True)
            else:
                os.truncate(appended.path, appended.start)
        except OSError:
            pass  # the next append cuts it back to the committed length

    def read_warc_record(
        self, warc_path: str | os.PathLike[str], warc_offset: int
    ) -> dict[str, Any]:
        """The record at ``warc_offset`` of ``warc_path`` (see ``read_warc_record_at``).

        A relative ``warc_path`` (as stored in ``pages``) is joined to
        ``cfg.warc_root`` and may not leave it; an absolute path is read as is.
        The check is on the path as written, not on where links lead, so a
        source folder that is a symlink (or a junction) to another disk works.
        """
        candidate = Path(warc_path)
        if candidate.is_absolute():
            path = candidate
        else:
            rel = PurePosixPath(str(warc_path).replace("\\", "/"))
            if rel.is_absolute() or any(part == ".." or ":" in part for part in rel.parts):
                raise ValueError(f"WARC path leaves the WARC root: {warc_path}")
            path = self.cfg.warc_root.joinpath(*rel.parts)
        return read_warc_record_at(path, int(warc_offset))

    def locate(self, digest: str | None) -> dict[str, Any] | None:
        """Where the page with this digest lives: ``dict(id, warc_path, warc_offset)``, or None.

        ``Page`` carries the digest but not the row id, so this is how a caller
        holding a Page (from ``find_capture`` or ``search_fts``) reaches its
        text (``get_text(id)``) and its WARC record (``read_warc_record``).
        ``warc_path`` and ``warc_offset`` are None for a text-only page.
        """
        key = _norm_digest(digest)
        if not key:
            return None
        rows = self._query("SELECT id, warc_path, warc_offset FROM pages WHERE digest = ?", (key,))
        if not rows:
            return None
        row = rows[0]
        offset = row["warc_offset"]
        return {
            "id": int(row["id"]),
            "warc_path": row["warc_path"],
            "warc_offset": None if offset is None else int(offset),
        }

    def get_page(self, page_id: int) -> Page | None:
        """The stored page, or None."""
        rows = self._query(f"SELECT {_PAGE_COLUMNS} FROM pages p WHERE p.id = ?", (page_id,))
        return self._page(rows[0]) if rows else None

    def get_text(self, page_id: int) -> str:
        """The stored clean text of a page; '' when there is no such page."""
        rows = self._query("SELECT text FROM pages WHERE id = ?", (page_id,))
        return (rows[0]["text"] or "") if rows else ""

    def search_fts(
        self,
        query: str,
        limit: int = 30,
        date_from: object = None,
        date_to: object = None,
    ) -> list[Page]:
        """Full-text search over title and text: any word may match, best (BM25) first.

        Each Page carries a ``snippet`` and a ``relevance`` (higher is better).
        The window applies to the effective date: the dateline, else the
        earliest known capture of the page's bytes (its own, or an earlier
        sighting of the same payload, which is then the capture the Page
        reports). Both ends are inclusive and a date-only ``date_to`` covers the
        whole day. With a window, pages with no date are left out; an
        unreadable bound matches nothing. Any query text is safe (see ``fts_query``).
        """
        match = fts_query(query)
        if not match or limit <= 0:
            return []
        usable, low, high = _window(date_from, date_to)
        if not usable:
            return []
        sql = (
            f"SELECT {_PAGE_COLUMNS}, "
            f"snippet(pages_fts, 1, '', '', '…', {_SNIPPET_TOKENS}) AS snip, "
            f"substr(p.text, 1, {_SNIPPET_FALLBACK_CHARS}) AS head, "
            "bm25(pages_fts, 2.0, 1.0) AS score "
            "FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid "
            "WHERE pages_fts MATCH ?"
        )
        params: list[Any] = [match]
        if low is not None:
            sql += f" AND {_EFFECTIVE_DATE} >= ?"
            params.append(low)
        if high is not None:
            sql += f" AND {_EFFECTIVE_DATE} <= ?"
            params.append(high)
        sql += " ORDER BY score, p.id LIMIT ?"
        params.append(min(int(limit), 1000))
        rows = self._query(sql, params)
        sightings = self._sightings(int(row["id"]) for row in rows)
        out: list[Page] = []
        for row in rows:
            snippet = (row["snip"] or "").strip() or (row["head"] or "").strip() or None
            out.append(
                self._page(
                    row,
                    snippet=snippet,
                    relevance=-float(row["score"]),
                    sighting=_earliest(row, sightings.get(int(row["id"]), [])),
                )
            )
        return out

    def links_for(self, page_id: int, kind: str | None = None) -> list[str]:
        """The outlinks and blogroll links of a page, in the order stored; ``kind`` picks one sort."""
        if kind is None:
            rows = self._query("SELECT url FROM links WHERE page_id = ? ORDER BY rowid", (page_id,))
        else:
            if kind not in LINK_KINDS:
                raise ValueError(f"link kind must be one of {LINK_KINDS}, got {kind!r}")
            rows = self._query(
                "SELECT url FROM links WHERE page_id = ? AND kind = ? ORDER BY rowid",
                (page_id, kind),
            )
        return [row["url"] for row in rows]

    def unseeded_pages(self, limit: int) -> list[dict[str, Any]]:
        """Pages whose links the frontier has not yet harvested, oldest first."""
        if limit <= 0:
            return []
        rows = self._query(
            "SELECT id, url, host, depth FROM pages WHERE seeded = 0 ORDER BY id LIMIT ?",
            (int(limit),),
        )
        return [
            {"id": int(r["id"]), "url": r["url"], "host": r["host"], "depth": int(r["depth"] or 0)}
            for r in rows
        ]

    def mark_seeded(self, page_id: int) -> None:
        """Record that the frontier has harvested this page's links."""
        with self._tx() as conn:
            conn.execute("UPDATE pages SET seeded = 1 WHERE id = ?", (page_id,))

    def record_fetch(self, host: str, fetches: int = 1, day: object = None) -> None:
        """Count fetch attempts of ``host`` (a host or a URL) for a UTC day (today by default).

        The fetch path calls this for every attempt, live or archived, whatever
        came of it (stored, a duplicate, a failure), so ``per_host_daily_cap``
        sees every request a host was sent.
        """
        if fetches < 0:
            raise ValueError("record_fetch: fetches must not be negative")
        name = host_of(host)
        if not name or not fetches:
            return
        key = _day_text(day, self._now())
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO host_fetches(day, host, fetches) VALUES (?, ?, ?) "
                "ON CONFLICT(day, host) DO UPDATE SET fetches = fetches + excluded.fetches",
                (key, name, int(fetches)),
            )

    def host_fetches_today(self, host: str) -> int:
        """Fetch attempts of ``host`` (a host or a URL) recorded today, by UTC day."""
        name = host_of(host)
        if not name:
            return 0
        rows = self._query(
            "SELECT fetches FROM host_fetches WHERE day = ? AND host = ?",
            (_day_text(None, self._now()), name),
        )
        return int(rows[0]["fetches"]) if rows else 0

    # ----------------------------------------------------------------- cache

    def cache_get(self, key: str, ttl_days: float) -> object | None:
        """The cached value for ``key`` if it is younger than ``ttl_days``, else None.

        A cached JSON ``null`` cannot be told from a miss; cache an empty list instead.
        """
        rows = self._query("SELECT fetched_at, json FROM cdx_cache WHERE query_key = ?", (key,))
        if not rows:
            return None
        age = self._clock() - float(rows[0]["fetched_at"])
        # A row stamped in the future (the clock was stepped back since) is not
        # fresh for ever: beyond a minute of skew it counts as expired.
        if age < -_CACHE_CLOCK_SKEW or age > float(ttl_days) * 86400.0:
            return None
        return json.loads(rows[0]["json"])

    def cache_put(self, key: str, obj: object) -> None:
        """Cache a JSON-serialisable value under ``key`` (the full query), stamped now."""
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cdx_cache(query_key, fetched_at, json) VALUES (?, ?, ?)",
                (key, float(self._clock()), payload),
            )

    # ----------------------------------------------------------------- queue

    def enqueue(
        self,
        url: str,
        *,
        reason: str,
        score: float,
        depth: int,
        when_ts: object = None,
        question: str | None = None,
    ) -> bool:
        """Put a URL on the frontier queue; False when the URL is already in the queue.

        A URL already waiting (state ``queued``) that is offered again with a
        higher score takes the higher score, and with it the new reason, depth,
        time and question, since those are what earned the score. A URL in any
        other state is left alone. ``when_ts`` (the time the caller wants a
        capture from) must be a readable date when given.
        """
        address = (url or "").strip()
        if not address:
            raise ValueError("enqueue: the URL is empty")
        value = float(score)
        if math.isnan(value):
            raise ValueError("enqueue: score is not a number")
        when = None
        if when_ts is not None and not (isinstance(when_ts, str) and not when_ts.strip()):
            when = to_iso(when_ts)  # type: ignore[arg-type]
            if when is None:
                raise ValueError(f"enqueue: not a date: {when_ts!r}")
        asked = _one_line(question) or None
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT INTO queue(url, host, reason, score, depth, added_at, state, when_ts, "
                "question) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?) ON CONFLICT(url) DO NOTHING",
                (
                    address,
                    host_of(address),
                    reason,
                    value,
                    int(depth),
                    to_iso(self._now()),
                    when,
                    asked,
                ),
            )
            if cursor.rowcount == 1:
                return True
            conn.execute(
                "UPDATE queue SET score = ?, reason = ?, depth = ?, when_ts = ?, question = ? "
                "WHERE url = ? AND state = 'queued' AND score < ?",
                (value, reason, int(depth), when, asked, address, value),
            )
        return False

    def next_queued(self, limit: int = 1) -> list[dict[str, Any]]:
        """The waiting URLs, highest score first, then the oldest; their state is not changed."""
        if limit <= 0:
            return []
        rows = self._query(
            "SELECT url, host, reason, score, depth, added_at, state, when_ts, question, note "
            "FROM queue WHERE state = 'queued' ORDER BY score DESC, added_at, rowid LIMIT ?",
            (int(limit),),
        )
        return [dict(row) for row in rows]

    def mark_queue(self, url: str, state: str, note: str | None = None) -> None:
        """Set the state (and note) of a queued URL; an unknown URL is ignored."""
        if state not in QUEUE_STATES:
            raise ValueError(f"queue state must be one of {QUEUE_STATES}, got {state!r}")
        with self._tx() as conn:
            conn.execute(
                "UPDATE queue SET state = ?, note = ? WHERE url = ?",
                (state, _one_line(note) or None, (url or "").strip()),
            )

    def queue_counts(self) -> dict[str, int]:
        """The number of queue rows in each state (every state present, zero included)."""
        counts = dict.fromkeys(QUEUE_STATES, 0)
        for row in self._query("SELECT state, COUNT(*) AS n FROM queue GROUP BY state"):
            counts[row["state"]] = int(row["n"])
        return counts

    # ---------------------------------------------------------------- budget

    def budget_spend(self, cdx_rows: int = 0, fetches: int = 0, day: object = None) -> None:
        """Add to the worker's spend for a UTC day (today by default)."""
        if cdx_rows < 0 or fetches < 0:
            raise ValueError("budget_spend: amounts must not be negative")
        key = _day_text(day, self._now())
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO budget(day, cdx_rows, fetches) VALUES (?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET cdx_rows = cdx_rows + excluded.cdx_rows, "
                "fetches = fetches + excluded.fetches",
                (key, int(cdx_rows), int(fetches)),
            )

    def budget_remaining(self, day: object = None) -> dict[str, int]:
        """What is left of the daily limits for a UTC day (today by default); never negative."""
        key = _day_text(day, self._now())
        rows = self._query("SELECT cdx_rows, fetches FROM budget WHERE day = ?", (key,))
        used_rows = int(rows[0]["cdx_rows"]) if rows else 0
        used_fetches = int(rows[0]["fetches"]) if rows else 0
        return {
            "cdx_rows": max(0, int(self.cfg.daily_cdx_rows) - used_rows),
            "fetches": max(0, int(self.cfg.daily_fetches) - used_fetches),
        }

    # ------------------------------------------------------------------ meta

    def meta_get(self, key: str, default: object = None) -> object:
        """A value stored with ``meta_set``, or ``default``."""
        rows = self._query("SELECT value FROM meta WHERE key = ?", (key,))
        if not rows or rows[0]["value"] is None:
            return default
        return json.loads(rows[0]["value"])

    def meta_set(self, key: str, value: object) -> None:
        """Store a small JSON-serialisable value under ``key``."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    # ----------------------------------------------------------------- stats

    def stats(self) -> dict[str, Any]:
        """Sizes for ``health()``: pages, hosts, WARC and database bytes, cache rows, queue counts."""
        with self._lock:
            pages = int(self._query("SELECT COUNT(*) AS n FROM pages")[0]["n"])
            hosts = int(self._query("SELECT COUNT(DISTINCT host) AS n FROM pages")[0]["n"])
            cache_rows = int(self._query("SELECT COUNT(*) AS n FROM cdx_cache")[0]["n"])
            queue = self.queue_counts()
        warc_bytes = _warc_bytes(self.cfg.warc_root)
        db_bytes = 0
        for suffix in ("", "-wal"):
            try:
                db_bytes += Path(f"{self.cfg.db_path}{suffix}").stat().st_size
            except OSError:
                continue
        return {
            "pages": pages,
            "hosts": hosts,
            "warc_bytes": warc_bytes,
            "db_bytes": db_bytes,
            "cache_rows": cache_rows,
            "queue": queue,
        }
