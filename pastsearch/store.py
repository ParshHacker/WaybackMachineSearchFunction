"""The local store: one SQLite file and one gzipped WARC file per source per day.

Everything pastsearch ever fetched ends up here, so that it is searchable
offline and never fetched twice (brief section 7).

SQLite (``cfg.db_path``, schema version 4)
    ``pages`` (one row per distinct payload digest) with an FTS5 index over
    title and text, ``captures`` (other URLs and times at which a stored
    payload was seen), ``links`` (outlinks and blogroll links of each page),
    ``cdx_cache`` (remote answers with their fetch time), ``queue`` (the
    snowball frontier), ``budget`` (the daily spend, per UTC day: CDX rows,
    fetches and requests sent to the Archive), ``host_fetches`` (fetch
    attempts per host and UTC day), ``asks`` (the questions callers asked,
    kept ``cfg.asks_retention_days`` days), ``warc_roots`` (folders of WARC
    and ARC files the operator downloaded, indexed where they lie),
    ``inputs`` (the collections the operator declared, with their licence;
    ``pages.input_id`` names the one a page came from), ``answers`` (the URLs
    each answer returned, kept a day, never the question) and ``meta``
    (small JSON values such as the last worker run). A version-2 or
    version-3 file is migrated in place when it is opened.

WARC (``cfg.warc_root / <source> / YYYY / MM / DD.warc.gz``)
    One ``response`` record per stored page, each its own gzip member, so a
    record can be read from its byte offset alone and pywb can index the files
    directly (``wb-manager add <coll> <file>``). The day is the UTC day of
    writing; ``WARC-Date`` is the time of the original capture, which for a
    page fetched from the Wayback Machine is years before the day of writing.
    Provenance rides in custom headers: ``X-Pastsearch-Source`` (the lane the
    bytes came from) and ``X-Pastsearch-Origin-Replay-URL`` (the archive's own
    replay link). The payload is stored decoded, so ``Content-Encoding``,
    ``Transfer-Encoding`` and ``Content-Length`` are dropped from the stored
    HTTP headers. A new day file starts with a ``warcinfo`` record.

Questions (patron privacy, DESIGN section 2, invariant 9)
    The question that caused a fetch is never written into a WARC file and
    never stored on a page or sighting row. It goes to ``asks`` (see
    ``Store.asks``), which keeps it for ``cfg.asks_retention_days`` days (0:
    never recorded): it is purged when the store opens and at least hourly
    while it stays open, readers never return an expired question, and the
    write-ahead log is emptied after a purge so no copy lingers there. Page
    and sighting rows
    only point at it (``ask_id``), and the pointer is cleared when the ask is
    purged. Records written before schema 3 may still carry an
    ``X-Pastsearch-Question`` header: the day files are never rewritten.

External WARC and ARC files (``cfg.external_warc_roots``)
    Bulk collections the operator downloaded are indexed in place, never
    copied: ``register_warc_root`` records a folder, ``add_indexed_page``
    stores a page row whose ``warc_path`` is ``@<root id>/<relative path>``,
    and ``read_warc_record`` reads the record from that file (WARC or ARC).

Inputs and answers (schema 4)
    ``Store.inputs`` declares a collection (an external WARC root, a
    Delicious dump) with its source and licence before any page from it is
    stored; ``add_page`` and ``add_indexed_page`` take ``input_id=`` and
    refuse an id that is not declared. ``Store.answers`` logs the URLs one
    answer returned under a random answer id, for ``ANSWER_RETENTION_S``
    seconds, so a later call (trails) can lead only to URLs that answer
    gave; it holds no question text and no window.

This module must never write a question into a WARC file, an input or the
answers log, never write to,
move or delete a file under an external root, never read outside the WARC root
or a configured external root through a stored path, and never make a network
request.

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

import base64
import json
import logging
import math
import operator
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from warcio.archiveiterator import ArchiveIterator
from warcio.exceptions import ArchiveLoadFailed
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch import __version__
from pastsearch.config import Config
from pastsearch.models import SOURCES, Page, date_basis_for
from pastsearch.util import end_of_day, host_of, parse_date, sha1_b32, to_iso, to_ts14, url_key

__all__ = [
    "ANSWER_RETENTION_S",
    "ARCHIVE_SOURCES",
    "INPUT_KINDS",
    "LINK_KINDS",
    "QUEUE_STATES",
    "SCHEMA_VERSION",
    "Answers",
    "Asks",
    "ExternalRootMissing",
    "Inputs",
    "Store",
    "StoredRecordUnreadable",
    "fts_query",
    "read_warc_record_at",
]

log = logging.getLogger("pastsearch")

QUEUE_STATES: tuple[str, ...] = ("queued", "done", "alive", "failed", "skipped")
LINK_KINDS: tuple[str, ...] = ("outlink", "blogroll")

# The kinds of input the operator can declare (Store.inputs): a folder of WARC or
# ARC files indexed in place, and a Delicious dump.
INPUT_KINDS: tuple[str, ...] = ("warc_root", "delicious")

# How long the answers log keeps the URLs of one answer (Store.answers), in seconds.
ANSWER_RETENTION_S = 86400

# 2: the captures and host_fetches tables.
# 3: asks (questions leave pages, captures and WARC headers), ask_id on pages and
#    captures, budget.wayback_requests, warc_roots (external files indexed in place).
# 4: inputs (declared collections and their licences), pages.input_id, answers
#    (the URLs each answer returned, kept ANSWER_RETENTION_S seconds).
SCHEMA_VERSION = 4

# Every statement is safe to run again over an existing file (IF NOT EXISTS).
# A version-2 file already has pages, captures and budget without the newer
# columns: those are added by _ADDED_COLUMNS, and the indexes on them come after
# (_LATE_INDEXES), so a migrated file and a new one end up with the same schema.
_SCHEMA_STATEMENTS: tuple[str, ...] = (
    # The question column is never written since schema 3 (it is always NULL);
    # it stays so a migrated file and a new one have the same columns.
    """CREATE TABLE IF NOT EXISTS pages (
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
        origin_replay_url TEXT,
        ask_id INTEGER,
        input_id TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS pages_url_key ON pages(url_key)",
    "CREATE INDEX IF NOT EXISTS pages_host_added ON pages(host, added_at)",
    "CREATE INDEX IF NOT EXISTS pages_unseeded ON pages(seeded, id)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
        title, text,
        content='pages', content_rowid='id',
        tokenize='porter unicode61 remove_diacritics 2'
    )""",
    """CREATE TRIGGER IF NOT EXISTS pages_fts_ai AFTER INSERT ON pages BEGIN
        INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS pages_fts_ad AFTER DELETE ON pages BEGIN
        INSERT INTO pages_fts(pages_fts, rowid, title, text)
            VALUES ('delete', old.id, old.title, old.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS pages_fts_au AFTER UPDATE OF title, text ON pages BEGIN
        INSERT INTO pages_fts(pages_fts, rowid, title, text)
            VALUES ('delete', old.id, old.title, old.text);
        INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
    END""",
    """CREATE TABLE IF NOT EXISTS links (
        page_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        kind TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS links_unique ON links(page_id, kind, url)",
    """CREATE TABLE IF NOT EXISTS cdx_cache (
        query_key TEXT PRIMARY KEY,
        fetched_at REAL NOT NULL,
        json TEXT NOT NULL
    )""",
    # queue.question is the one place question text stays outside asks: the
    # frontier needs it. It follows the same retention (Asks.purge clears it).
    """CREATE TABLE IF NOT EXISTS queue (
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
    )""",
    "CREATE INDEX IF NOT EXISTS queue_next ON queue(state, score DESC, added_at)",
    """CREATE TABLE IF NOT EXISTS budget (
        day TEXT PRIMARY KEY,
        cdx_rows INTEGER NOT NULL DEFAULT 0,
        fetches INTEGER NOT NULL DEFAULT 0,
        wayback_requests INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )""",
    # Other sightings of a stored payload: the same bytes at another URL or
    # capture time. The page row keeps the body (and its one WARC record); these
    # rows keep the evidence that the bytes also existed there and then. The
    # question column is always NULL since schema 3, as on pages.
    """CREATE TABLE IF NOT EXISTS captures (
        page_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        url_key TEXT NOT NULL,
        capture_ts TEXT,
        source TEXT NOT NULL,
        origin_replay_url TEXT,
        question TEXT,
        added_at TEXT NOT NULL,
        ask_id INTEGER
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS captures_unique
        ON captures(page_id, url_key, coalesce(capture_ts, ''))""",
    "CREATE INDEX IF NOT EXISTS captures_url_key ON captures(url_key)",
    # Fetch attempts per host and UTC day, whatever came of them (per_host_daily_cap).
    """CREATE TABLE IF NOT EXISTS host_fetches (
        day TEXT NOT NULL,
        host TEXT NOT NULL,
        fetches INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, host)
    )""",
    # The questions callers asked, for the operator's review (Store.asks). Ids
    # are never reused, so a stale ask_id can never point at a newer question.
    """CREATE TABLE IF NOT EXISTS asks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        asked_at TEXT NOT NULL,
        tool TEXT,
        question TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS asks_asked_at ON asks(asked_at)",
    # Folders of WARC and ARC files indexed where they lie (register_warc_root).
    """CREATE TABLE IF NOT EXISTS warc_roots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL UNIQUE,
        added_at TEXT NOT NULL
    )""",
    # Collections the operator declared (Store.inputs). No question text.
    """CREATE TABLE IF NOT EXISTS inputs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        licence TEXT NOT NULL,
        licence_evidence TEXT NOT NULL DEFAULT '',
        root_id INTEGER,
        added_at TEXT NOT NULL
    )""",
    # The URLs each answer returned (Store.answers), kept ANSWER_RETENTION_S
    # seconds. No question text and no window. The rowid keeps the put order.
    """CREATE TABLE IF NOT EXISTS answers (
        answer_id TEXT NOT NULL,
        url_key TEXT NOT NULL,
        url TEXT NOT NULL,
        hit_id TEXT,
        created_at REAL NOT NULL,
        PRIMARY KEY (answer_id, url_key)
    )""",
    "CREATE INDEX IF NOT EXISTS answers_created ON answers(created_at)",
)

# Columns an older file lacks: (table, column, declaration). Version 2 lacks all
# of them, version 3 only input_id; they are added in this order, so a migrated
# file and a new one have the same columns in the same order.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("pages", "ask_id", "INTEGER"),
    ("captures", "ask_id", "INTEGER"),
    ("budget", "wayback_requests", "INTEGER NOT NULL DEFAULT 0"),
    ("pages", "input_id", "TEXT"),
)

_LATE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS pages_ask ON pages(ask_id)",
    "CREATE INDEX IF NOT EXISTS captures_ask ON captures(ask_id)",
    "CREATE INDEX IF NOT EXISTS pages_input ON pages(input_id)",
)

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
# from the archive and is never filled in with "now". "bulk" is a collection
# the operator downloaded (Common Crawl, the GeoCities torrent, ...).
ARCHIVE_SOURCES = frozenset({"wayback", "commoncrawl", "arquivo", "bulk"})

# warc_path of a record in an external file: "@<root id>/<path relative to the root>".
_EXTERNAL_PREFIX = "@"
_EXTERNAL_RE = re.compile(r"@([0-9]+)/(.+)", re.DOTALL)
_MAX_ROWID = 2**63 - 1

# Meta key of the committed length of one WARC day file.
_WARC_END_KEY = "warc_end:"

# HTTP headers that describe the transfer, not the payload. The stored payload
# is decoded, so keeping them would make the record lie about its own bytes.
_DROP_HTTP_HEADERS = frozenset({"content-encoding", "transfer-encoding", "content-length"})

_TOKEN_RE = re.compile(r"\w+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# An address inside cached JSON or a cache key (Store.purge).
_ADDRESS_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
# Asks are purged at least this often (store clock seconds) while a store stays open.
_ASKS_PURGE_INTERVAL = 3600.0
_DATE_ONLY_RE = re.compile(r"^[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?$|^[0-9]{6}(?:[0-9]{2})?$")
_MAX_QUERY_TOKENS = 64
_CACHE_CLOCK_SKEW = 60.0  # seconds a cache row may seem to come from the future
_MAX_HEADER_CHARS = 2000
_MAX_TOOL_CHARS = 200
_SNIPPET_TOKENS = 32
_SNIPPET_FALLBACK_CHARS = 240
_CHUNK = 500  # ids per "IN (...)" list, well below SQLite's variable limit
_INPUT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,63}")
_MAX_LICENCE_CHARS = 200
_MAX_LICENCE_EVIDENCE_CHARS = 500
_ANSWER_ID_RE = re.compile(r"a[a-z2-7]{26}")
_INPUT_FIELDS = ("kind", "source_id", "licence", "licence_evidence", "root_id")


class ExternalRootMissing(FileNotFoundError):
    """The folder of a registered external WARC root is gone (an unplugged disk, a moved folder).

    Raised when a record under it is read, never when the store opens: the rest
    of the store keeps working, and the pages stay searchable.
    """


class StoredRecordUnreadable(ValueError):
    """A stored record location cannot be read: no record at the offset, or its root is unknown.

    It is a ``ValueError`` (callers that catch one keep working), but it
    describes the store's own data, not the caller's input, so it declares the
    error kind ``internal``. Its message never names a file or folder, because
    ``envelope`` shows the text of a class that declares its kind; ``path``
    holds the file or folder for the operator's own logs, ``where`` the stored
    location (``@<root id>/...`` or a day file) it was read from.
    """

    error_kind = "internal"

    def __init__(self, message: str, *, path: str | None = None, where: str | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.where = where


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


def _safe_rel(
    value: object, what: str = "WARC path", *, windows: bool | None = None
) -> PurePosixPath:
    """A relative path that stays below its root, with forward slashes; else ValueError.

    Checked as written, without resolving links: an absolute path, a ``..``
    part, a first part that looks like a drive (``C:x``, ``C:\\x``), a UNC
    path and an empty path are refused on every system. Backslashes count as
    separators. Any other ``:`` in a name is refused only on Windows
    (``windows`` None means "this system is Windows"), where it would name an
    alternate data stream; on Linux a colon is an ordinary character, and WARC
    tools put ISO timestamps (``crawl-2009-01-01T12:00:00Z.warc.gz``) in names.
    """
    if not isinstance(value, str | os.PathLike):
        raise ValueError(f"{what} must be a path, got {value!r}")
    text = os.fspath(value)
    if not isinstance(text, str):
        raise ValueError(f"{what} must be text, got {value!r}")
    on_windows = os.name == "nt" if windows is None else windows
    rel = PurePosixPath(text.replace("\\", "/"))
    if (
        not rel.parts
        or rel.is_absolute()
        or text.startswith(("/", "\\"))
        or _DRIVE_RE.match(rel.parts[0]) is not None
        or any(part == ".." or (on_windows and ":" in part) for part in rel.parts)
    ):
        raise ValueError(f"{what} leaves its root: {text!r}")
    return rel


def _addresses_in(query_key: str, payload: str) -> list[str]:
    """Every ``http(s)://`` address in a cache row's key and in any string of its JSON.

    A payload that is not JSON is searched as text. Used by ``Store.purge``,
    which drops a cached answer that names an excluded address anywhere.
    """
    found = _ADDRESS_RE.findall(str(query_key))
    try:
        stack: list[object] = [json.loads(payload)]
    except (TypeError, ValueError):
        return found + _ADDRESS_RE.findall(str(payload))
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            found.extend(_ADDRESS_RE.findall(value))
        elif isinstance(value, dict):
            stack.extend(value.keys())
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return found


def _whole_number(value: object, what: str) -> int:
    """``value`` as an int when it is an integer type (``__index__``, not a bool); else ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a whole number, got {value!r}")
    try:
        return operator.index(value)  # type: ignore[arg-type]
    except TypeError:
        raise ValueError(f"{what} must be a whole number, got {value!r}") from None


def _ask_question(question: object) -> str:
    """A question cleaned to one line (at most 2000 characters); ValueError if none is left."""
    if not isinstance(question, str):
        raise ValueError(f"a question must be text, got {type(question).__name__}")
    text = _one_line(question)
    if not text:
        raise ValueError("a question must not be blank")
    return text


def _ask_tool(tool: object) -> str | None:
    """The tool name cleaned to one line (at most 200 characters); None when blank."""
    if tool is None:
        return None
    if not isinstance(tool, str):
        raise ValueError(f"a tool name must be text, got {type(tool).__name__}")
    return _one_line(tool, _MAX_TOOL_CHARS) or None


def _absolute(value: object, what: str) -> Path:
    """An absolute, lexically normalised path (``..`` collapsed, links not followed); else ValueError."""
    if not isinstance(value, str | os.PathLike):
        raise ValueError(f"{what} must be a path, got {value!r}")
    text = os.fspath(value)
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{what} must not be empty")
    return Path(os.path.abspath(os.path.expanduser(text.strip())))


def _is_within(path: Path, root: Path) -> bool:
    """True when ``path`` is ``root`` or lies below it, compared as written (case per the OS)."""
    inner, outer = os.path.normcase(str(path)), os.path.normcase(str(root))
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:  # different drives on Windows
        return False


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
    transfer or content encoding removed. An ARC record is read as the WARC
    record it converts to (warcio's ``arc2warc``), so its headers carry the
    same names (``WARC-Target-URI``, ``WARC-Date``). The file may be gzipped
    per record or plain. ValueError when the offset is negative, and
    ``StoredRecordUnreadable`` (a ValueError whose message names no path) when
    no record starts there; OSError when the file cannot be read.
    """
    offset = _whole_number(offset, "a WARC offset")
    if offset < 0:
        raise ValueError(f"negative WARC offset: {offset}")
    with open(path, "rb") as handle:
        handle.seek(offset)
        iterator = ArchiveIterator(handle, arc2warc=True)
        try:
            record = next(iter(iterator), None)
        except ArchiveLoadFailed:  # the offset points inside a record, or at junk
            record = None
        if record is None:
            raise StoredRecordUnreadable(
                f"no WARC record starts at offset {offset} of the stored file",
                path=os.fspath(path),
            )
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


@dataclass(frozen=True)
class _External:
    """Where a record of an external WARC or ARC file lies (``add_indexed_page``)."""

    root_id: int
    rel: str  # posix path relative to the root
    offset: int

    @property
    def warc_path(self) -> str:
        return f"{_EXTERNAL_PREFIX}{self.root_id}/{self.rel}"


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]


def _stored_version(conn: sqlite3.Connection) -> int | None:
    """The schema version recorded in ``meta``, or None for a new (or unversioned) file."""
    if "value" not in _columns(conn, "meta"):
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(json.loads(row[0]))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------- asks


class Asks:
    """The questions callers asked, kept for the operator's review and then forgotten.

    Reached as ``Store.asks``. A question is recorded with the time it was
    asked and, optionally, the tool that received it. It is kept for
    ``cfg.asks_retention_days`` days; 0 means questions are never recorded.
    Page and sighting rows point at an ask (``ask_id``), never hold its text,
    and the pointer is cleared when the ask is purged. Questions never reach a
    WARC file. Metering elsewhere counts requests, never this text.
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    @property
    def retention_days(self) -> int:
        """Days a question is kept (``cfg.asks_retention_days``); 0 means never recorded."""
        return max(0, int(self._store.cfg.asks_retention_days))

    def record(self, question: str, tool: str | None = None) -> int | None:
        """Record a question; returns its id, or None (and nothing is stored) when retention is 0.

        The text is cleaned to one line of at most 2000 characters and ``tool``
        to at most 200. A question that is not text or is blank, or a tool name
        that is not text, raises ``ValueError``.
        """
        text, tool_name = _ask_question(question), _ask_tool(tool)
        if self.retention_days <= 0:
            return None
        store = self._store
        store._keep_asks_fresh()
        with store._tx() as conn:
            return store._insert_ask(conn, text, tool_name, store._now())

    def purge(self, older_than_days: float | None = None) -> int:
        """Delete asks at least ``older_than_days`` old (default: the retention); returns how many.

        Page and sighting rows that pointed at a purged ask keep no pointer
        (``ask_id`` becomes NULL), and question text on frontier queue rows
        added before the same cut-off is cleared. ``older_than_days`` 0 purges
        every ask and every queued question, whatever their time stamps say.
        Any other purge also forgets asks and queued questions stamped more
        than a minute in the future: after the clock steps back they would
        otherwise outlive the retention by the size of the step. A negative,
        non-finite or non-numeric value raises ``ValueError``.

        When anything was removed, the write-ahead log is checkpointed and cut
        to nothing (``PRAGMA wal_checkpoint(TRUNCATE)``), so the purged text
        leaves no copy in ``store.db-wal`` either. The store runs this with
        the retention when it opens and again at least once an hour while it
        stays open (on the next read or write of a question), and every read
        hides questions older than the retention in between.
        """
        days: object = self.retention_days if older_than_days is None else older_than_days
        if isinstance(days, bool) or not isinstance(days, int | float):
            raise ValueError(f"older_than_days must be a number, got {days!r}")
        if not math.isfinite(days) or days < 0:
            raise ValueError(f"older_than_days must be a finite number >= 0, got {days!r}")
        store = self._store
        now = store._now()
        latest = to_iso(now + timedelta(seconds=_CACHE_CLOCK_SKEW))
        if days == 0:
            asks_where, queue_where, params = "1 = 1", "1 = 1", ()
        else:
            try:
                cutoff = to_iso(now - timedelta(days=float(days)))
            except OverflowError:  # further back than any date: nothing is that old
                cutoff = None
            if cutoff is None:
                asks_where, queue_where, params = "asked_at > ?", "added_at > ?", (latest,)
            else:
                asks_where = "(asked_at <= ? OR asked_at > ?)"
                queue_where = "(added_at <= ? OR added_at > ?)"
                params = (cutoff, latest)
        with store._lock:
            store._asks_purged_at = float(store._clock())
            with store._tx() as conn:
                for table in ("pages", "captures"):
                    conn.execute(
                        f"UPDATE {table} SET ask_id = NULL "
                        f"WHERE ask_id IN (SELECT id FROM asks WHERE {asks_where})",
                        params,
                    )
                removed = max(
                    0, int(conn.execute(f"DELETE FROM asks WHERE {asks_where}", params).rowcount)
                )
                cleared = conn.execute(
                    f"UPDATE queue SET question = NULL WHERE question IS NOT NULL AND {queue_where}",
                    params,
                ).rowcount
            if removed or cleared > 0:
                store._truncate_wal()
        return removed

    def get(self, ask_id: int) -> dict[str, Any] | None:
        """``dict(id, asked_at, tool, question)`` of one ask, or None when it is not on record.

        An ask older than the retention is not on record, even before the
        hourly purge has deleted it.
        """
        wanted = _whole_number(ask_id, "ask_id")
        kept = self._kept()
        if kept is None:
            return None
        rows = self._store._query(
            "SELECT id, asked_at, tool, question FROM asks "
            "WHERE id = ? AND asked_at > ? AND asked_at <= ?",
            (wanted, *kept),
        )
        return dict(rows[0]) if rows else None

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """The newest asks first, at most ``limit`` (for the operator's review); never expired ones."""
        if _whole_number(limit, "limit") <= 0:
            return []
        kept = self._kept()
        if kept is None:
            return []
        rows = self._store._query(
            "SELECT id, asked_at, tool, question FROM asks WHERE asked_at > ? AND asked_at <= ? "
            "ORDER BY asked_at DESC, id DESC LIMIT ?",
            (*kept, min(int(limit), 10000)),
        )
        return [dict(row) for row in rows]

    def count(self) -> int:
        """How many asks are on record (never counting expired ones)."""
        kept = self._kept()
        if kept is None:
            return 0
        rows = self._store._query(
            "SELECT COUNT(*) AS n FROM asks WHERE asked_at > ? AND asked_at <= ?", kept
        )
        return int(rows[0]["n"])

    def _kept(self) -> tuple[str, str] | None:
        """``(after, until)``: asks stamped in ``after < asked_at <= until`` are kept; None: none are.

        Runs the hourly retention purge first (``Store._keep_asks_fresh``).
        """
        self._store._keep_asks_fresh()
        return self._store._kept_window()


# -------------------------------------------------------------------- inputs


def _input_id(value: object) -> str:
    """A declared input id (``^[a-z0-9][a-z0-9_.-]{0,63}$``); else ValueError."""
    if not isinstance(value, str) or _INPUT_ID_RE.fullmatch(value) is None:
        raise ValueError(
            "an input id must be 1 to 64 characters of a-z, 0-9, '_', '.' and '-', "
            f"starting with a letter or digit; got {value!r}"
        )
    return value


def _input_text(value: object, what: str, limit: int, *, required: bool) -> str:
    """One line of text for an input field, trimmed; ValueError if empty (when required) or too long."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text, got {type(value).__name__}")
    if _CONTROL_RE.search(value):
        raise ValueError(f"{what} must be one line of text without control characters")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{what} must not be empty")
    if len(text) > limit:
        raise ValueError(f"{what} must be at most {limit} characters, got {len(text)}")
    return text


def _input_dict(row: sqlite3.Row) -> dict[str, Any]:
    root = row["root_id"]
    return {
        "id": row["id"],
        "kind": row["kind"],
        "source_id": row["source_id"],
        "licence": row["licence"],
        "licence_evidence": row["licence_evidence"],
        "root_id": None if root is None else int(root),
        "added_at": row["added_at"],
    }


class Inputs:
    """The collections the operator declared, each with its source and licence (schema 4).

    Reached as ``Store.inputs``. A collection (a folder of WARC or ARC files
    indexed in place, a Delicious dump) is declared once, under an id the
    operator chooses, before any page from it is stored; ``add_page`` and
    ``add_indexed_page`` take ``input_id=`` and refuse an id that is not
    declared, so every bulk-ingested row names the collection and licence it
    came from. Declarations are never changed: registering the same id with
    another value is refused. No question text is stored here.
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    def register(
        self,
        input_id: str,
        *,
        kind: str,
        source_id: str,
        licence: str,
        licence_evidence: str = "",
        root_id: int | None = None,
    ) -> dict[str, Any]:
        """Declare an input; returns ``get(input_id)``.

        Idempotent: registering an id again with every field equal to the
        stored row changes nothing (``added_at`` stays the first one).
        ``licence`` and ``licence_evidence`` are trimmed one-line text.

        Raises ``ValueError`` (and writes nothing) for: an id that does not
        match ``^[a-z0-9][a-z0-9_.-]{0,63}$``; a ``kind`` not in
        ``INPUT_KINDS``; a ``source_id`` not in ``models.SOURCES``; a licence
        that is not text, is empty, holds a control character or is over 200
        characters; ``licence_evidence`` likewise over 500 characters;
        ``root_id`` missing for ``"warc_root"``, given for another kind, not a
        whole number or not a root registered with ``register_warc_root``; an
        id already registered with any different field (the message names the
        field, never its values).
        """
        ident = _input_id(input_id)
        if not isinstance(kind, str) or kind not in INPUT_KINDS:
            raise ValueError(f"kind must be one of {INPUT_KINDS}, got {kind!r}")
        if not isinstance(source_id, str) or source_id not in SOURCES:
            raise ValueError(f"source_id must be one of {SOURCES}, got {source_id!r}")
        text = _input_text(licence, "licence", _MAX_LICENCE_CHARS, required=True)
        evidence = _input_text(
            licence_evidence, "licence_evidence", _MAX_LICENCE_EVIDENCE_CHARS, required=False
        )
        root: int | None = None
        if kind == "warc_root":
            if root_id is None:
                raise ValueError("an input of kind 'warc_root' needs the root_id of its folder")
            root = _whole_number(root_id, "root_id")
        elif root_id is not None:
            raise ValueError(f"root_id is only for an input of kind 'warc_root', not {kind!r}")
        wanted = {
            "kind": kind,
            "source_id": source_id,
            "licence": text,
            "licence_evidence": evidence,
            "root_id": root,
        }
        store = self._store
        with store._tx() as conn:
            if root is not None and (
                conn.execute("SELECT 1 FROM warc_roots WHERE id = ?", (root,)).fetchone() is None
            ):
                raise ValueError(f"root_id {root} is not a registered external WARC root")
            row = conn.execute("SELECT * FROM inputs WHERE id = ?", (ident,)).fetchone()
            if row is not None:
                stored = _input_dict(row)
                for name in _INPUT_FIELDS:
                    if stored[name] != wanted[name]:
                        raise ValueError(
                            f"input {ident!r} is already registered with a different {name}"
                        )
            else:
                conn.execute(
                    "INSERT INTO inputs(id, kind, source_id, licence, licence_evidence, root_id, "
                    "added_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (ident, kind, source_id, text, evidence, root, to_iso(store._now())),
                )
        found = self.get(ident)
        assert found is not None
        return found

    def get(self, input_id: str) -> dict[str, Any] | None:
        """The declared input: ``dict(id, kind, source_id, licence, licence_evidence, root_id,
        added_at)``, or None when no input has that id. An id that is not text raises ``ValueError``.
        """
        if not isinstance(input_id, str):
            raise ValueError(f"an input id must be text, got {type(input_id).__name__}")
        rows = self._store._query("SELECT * FROM inputs WHERE id = ?", (input_id,))
        return _input_dict(rows[0]) if rows else None

    def list(self) -> list[dict[str, Any]]:
        """Every declared input (as ``get`` gives it), ordered by id."""
        return [_input_dict(row) for row in self._store._query("SELECT * FROM inputs ORDER BY id")]


# ------------------------------------------------------------------- answers


def _new_answer_id() -> str:
    """``"a"`` and 26 lower-case base32 characters from 16 random bytes."""
    return "a" + base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=").lower()


class Answers:
    """The URLs each answer returned, kept ``ANSWER_RETENTION_S`` seconds (schema 4).

    Reached as ``Store.answers``. A tool that answers logs the URLs it
    returned (``put``) and hands the caller the answer id; a later call that
    leads on from that answer (trails) may lead only to URLs the answer
    itself returned (``has``). The log never holds question text or the
    window, and an answer older than the retention is forgotten: readers
    never return it, and ``put`` deletes it. A row stamped more than a
    minute in the future (the clock was stepped back since) counts as
    expired. Times come from the store clock.
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    def put(self, urls: Iterable[str], hit_ids: Iterable[str | None] | None = None) -> str:
        """Log the URLs one answer returned; returns a new answer id.

        The id is ``"a"`` and 26 lower-case base32 characters made from
        ``secrets.token_bytes(16)`` (``^a[a-z2-7]{26}$``), never one already
        in the log. URLs are matched by ``util.url_key``; a URL whose key is
        already in this answer is skipped (the first one wins, with its hit
        id). ``hit_ids``, when given, runs parallel to ``urls`` (each a
        string or None). Rows older than the retention are purged first. An
        empty list is allowed and still gives an id.

        Raises ``ValueError`` (and logs nothing) when ``urls`` or ``hit_ids``
        is a single string or not iterable, a URL is not text or has no host,
        a hit id is not text or None, or the two lengths differ.
        """
        if isinstance(urls, str | bytes) or not isinstance(urls, Iterable):
            raise ValueError("urls must be an iterable of URLs, not a single string")
        url_list = list(urls)
        if hit_ids is None:
            id_list: list[str | None] = [None] * len(url_list)
        else:
            if isinstance(hit_ids, str | bytes) or not isinstance(hit_ids, Iterable):
                raise ValueError("hit_ids must be an iterable of hit ids, not a single string")
            id_list = list(hit_ids)
            if len(id_list) != len(url_list):
                raise ValueError(
                    f"hit_ids must run parallel to urls: {len(id_list)} ids for "
                    f"{len(url_list)} URLs"
                )
        rows: list[tuple[str, str, str | None]] = []
        seen: set[str] = set()
        for url, hit_id in zip(url_list, id_list, strict=True):
            if not isinstance(url, str) or not url.strip():
                raise ValueError("each URL of an answer must be non-empty text")
            if hit_id is not None and not isinstance(hit_id, str):
                raise ValueError(f"a hit id must be text or None, got {type(hit_id).__name__}")
            key = url_key(url)
            if not key:
                raise ValueError(f"not a URL with a host: {url!r}")
            if key in seen:
                continue
            seen.add(key)
            rows.append((key, url.strip(), hit_id))
        store = self._store
        with store._lock:
            self.purge()
            created = float(store._clock())
            with store._tx() as conn:
                answer_id = _new_answer_id()
                while conn.execute(
                    "SELECT 1 FROM answers WHERE answer_id = ? LIMIT 1", (answer_id,)
                ).fetchone():
                    answer_id = _new_answer_id()  # pragma: no cover - 2**-128 odds
                conn.executemany(
                    "INSERT OR IGNORE INTO answers(answer_id, url_key, url, hit_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(answer_id, key, url, hit_id, created) for key, url, hit_id in rows],
                )
        return answer_id

    def has(self, answer_id: str, url: str) -> bool:
        """True when ``url`` (by ``url_key``) is in that answer and the answer is younger than
        the retention. A malformed or unknown id, an expired answer, or a ``url`` that is not
        text gives False, never an exception.
        """
        if not _is_answer_id(answer_id) or not isinstance(url, str):
            return False
        key = url_key(url)
        if not key:
            return False
        low, high = self._kept()
        rows = self._store._query(
            "SELECT 1 FROM answers WHERE answer_id = ? AND url_key = ? "
            "AND created_at > ? AND created_at <= ?",
            (answer_id, key, low, high),
        )
        return bool(rows)

    def urls(self, answer_id: str) -> list[str]:
        """The URLs of that answer in ``put`` order; [] when the id is malformed, unknown or expired."""
        if not _is_answer_id(answer_id):
            return []
        low, high = self._kept()
        rows = self._store._query(
            "SELECT url FROM answers WHERE answer_id = ? AND created_at > ? AND created_at <= ? "
            "ORDER BY rowid",
            (answer_id, low, high),
        )
        return [str(row["url"]) for row in rows]

    def url_of(self, answer_id: str, hit_id: str) -> str | None:
        """The URL logged with ``hit_id`` in that answer; None when there is none (or it expired)."""
        if not _is_answer_id(answer_id) or not isinstance(hit_id, str) or not hit_id:
            return None
        low, high = self._kept()
        rows = self._store._query(
            "SELECT url FROM answers WHERE answer_id = ? AND hit_id = ? "
            "AND created_at > ? AND created_at <= ? ORDER BY rowid LIMIT 1",
            (answer_id, hit_id, low, high),
        )
        return str(rows[0]["url"]) if rows else None

    def hit_id_of(self, answer_id: str, url: str) -> str | None:
        """The hit id logged with ``url`` (matched by ``url_key``) in that answer.

        The inverse of ``url_of``, for trails. None when the id is malformed,
        unknown or expired, when ``url`` is not text or has no host, when the
        answer did not return it, or when it was logged without a hit id
        (a dead page's archived copy). Never raises.
        """
        if not _is_answer_id(answer_id) or not isinstance(url, str):
            return None
        key = url_key(url)
        if not key:
            return None
        low, high = self._kept()
        rows = self._store._query(
            "SELECT hit_id FROM answers WHERE answer_id = ? AND url_key = ? "
            "AND created_at > ? AND created_at <= ?",
            (answer_id, key, low, high),
        )
        if not rows or rows[0]["hit_id"] is None:
            return None
        return str(rows[0]["hit_id"])

    def purge(self, older_than_s: float = ANSWER_RETENTION_S) -> int:
        """Delete answer rows at least ``older_than_s`` seconds old; returns how many.

        Rows stamped more than a minute in the future go too (after the clock
        steps back they would outlive the retention). ``older_than_s`` 0
        deletes every row. A negative, non-finite or non-numeric value raises
        ``ValueError``.
        """
        seconds: object = older_than_s
        if isinstance(seconds, bool) or not isinstance(seconds, int | float):
            raise ValueError(f"older_than_s must be a number, got {seconds!r}")
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"older_than_s must be a finite number >= 0, got {seconds!r}")
        store = self._store
        with store._lock:
            now = float(store._clock())
            with store._tx() as conn:
                if seconds == 0:
                    cursor = conn.execute("DELETE FROM answers")
                else:
                    cursor = conn.execute(
                        "DELETE FROM answers WHERE created_at <= ? OR created_at > ?",
                        (now - float(seconds), now + _CACHE_CLOCK_SKEW),
                    )
                return max(0, int(cursor.rowcount))

    def _kept(self) -> tuple[float, float]:
        """``(after, until)``: rows stamped in ``after < created_at <= until`` are not expired."""
        now = float(self._store._clock())
        return now - float(ANSWER_RETENTION_S), now + _CACHE_CLOCK_SKEW


def _is_answer_id(value: object) -> bool:
    return isinstance(value, str) and _ANSWER_ID_RE.fullmatch(value) is not None


# --------------------------------------------------------------------- store


class Store:
    """The SQLite store and the WARC files. See the module docstring.

    ``clock`` returns Unix seconds; it decides the UTC day (WARC day files,
    budgets, ``host_fetches_today``), ``added_at``, ``asked_at`` and the age of
    cache rows and asks. Tests pass a fake one.

    Opening a store creates or migrates the schema (a version-2 file is
    upgraded in place: question text moves from pages and sightings to
    ``asks``; a version-3 file gains ``inputs``, ``answers`` and
    ``pages.input_id``) and then purges asks older than the retention (again
    at least hourly while it stays open, see ``Asks.purge``) and expired
    answers. A file written by a newer pastsearch (a higher schema version)
    raises ``RuntimeError``. External WARC roots are not looked at when the
    store opens.

    ``asks``, ``inputs`` and ``answers`` are the ``Asks``, ``Inputs`` and
    ``Answers`` of this store.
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
        self.asks = Asks(self)
        self.inputs = Inputs(self)
        self.answers = Answers(self)
        self._asks_purged_at: float | None = None  # store clock of the last retention purge
        try:
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=30000")
                # Deleted content (purged questions, purged pages) is overwritten
                # with zeros instead of lingering in free pages of the file.
                self._conn.execute("PRAGMA secure_delete=ON")
                self._migrate()
                self._fts_secure_delete()
            self.asks.purge()
            self.answers.purge()
        except BaseException:
            self.close()
            raise

    def _migrate(self) -> None:
        """Create the schema, or bring an older file up to ``SCHEMA_VERSION``, in one transaction."""
        with self._tx() as conn:
            found = _stored_version(conn)
            if found is not None and found > SCHEMA_VERSION:
                raise RuntimeError(
                    f"the store at {self.cfg.db_path} has schema version {found}, newer than "
                    f"this pastsearch understands ({SCHEMA_VERSION}); upgrade pastsearch"
                )
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            for table, column, declaration in _ADDED_COLUMNS:
                if column not in _columns(conn, table):
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            for statement in _LATE_INDEXES:
                conn.execute(statement)
            self._move_questions(conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                (json.dumps(SCHEMA_VERSION),),
            )

    @staticmethod
    def _move_questions(conn: sqlite3.Connection) -> None:
        """Move question text left on page and sighting rows (a version-2 file) into ``asks``.

        Each distinct (question, time added) becomes one ask, dated by the
        row's ``added_at``; the row points at it and its question column is
        emptied. The retention purge that follows the migration then forgets
        the old ones. A blank question is just emptied.
        """
        made: dict[tuple[str, str], int] = {}
        for table, key in (("pages", "id"), ("captures", "rowid")):
            rows = conn.execute(
                f"SELECT {key} AS rid, question, added_at FROM {table} WHERE question IS NOT NULL"
            ).fetchall()
            updates: list[tuple[int | None, int]] = []
            for row in rows:
                text = _one_line(row["question"])
                ask: int | None = None
                if text:
                    pair = (text, str(row["added_at"]))
                    if pair not in made:
                        cursor = conn.execute(
                            "INSERT INTO asks(asked_at, tool, question) VALUES (?, NULL, ?)",
                            (pair[1], text),
                        )
                        made[pair] = int(cursor.lastrowid or 0)
                    ask = made[pair]
                updates.append((ask, int(row["rid"])))
            conn.executemany(
                f"UPDATE {table} SET ask_id = coalesce(ask_id, ?), question = NULL WHERE {key} = ?",
                updates,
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

    def _keep_asks_fresh(self) -> None:
        """Run the asks retention purge when the last one is an hour old, or the clock stepped back.

        Called before every read or write of question text, so a store that
        stays open for months (``serve``) still forgets questions on time. A
        purge that fails on a busy or locked database is logged and tried
        again an hour later; the readers hide expired questions meanwhile.
        """
        last = self._asks_purged_at
        if last is not None and 0.0 <= float(self._clock()) - last < _ASKS_PURGE_INTERVAL:
            return
        try:
            self.asks.purge()
        except sqlite3.OperationalError as exc:
            log.warning("pastsearch: the hourly purge of expired questions failed: %r", exc)

    def _kept_window(self) -> tuple[str, str] | None:
        """``(after, until)`` ISO times of the question text kept now; None when none is (retention 0).

        Kept means stamped after the retention cut-off and at most a minute in
        the future (``Asks.purge`` forgets the rest).
        """
        days = self.asks.retention_days
        if days <= 0:
            return None
        now = self._now()
        until = to_iso(now + timedelta(seconds=_CACHE_CLOCK_SKEW))
        try:
            after = to_iso(now - timedelta(days=days))
        except OverflowError:
            after = ""
        return after or "", until or ""

    def _fts_secure_delete(self) -> None:
        """Ask the full-text index to remove a deleted row's words at once (SQLite 3.42 or later).

        Without it FTS5 only marks a row deleted and keeps its words, with
        their positions, in an older segment of the index until a later merge;
        ``PRAGMA secure_delete`` does not reach them. The setting is kept in
        the index itself, so it is written only when it is not on yet. An
        older SQLite does not know the option: ``purge`` then relies on its
        own rewrite of the index (``_fts_rewrite``). Never raises.
        """
        try:
            row = self._conn.execute(
                "SELECT v FROM pages_fts_config WHERE k = 'secure-delete'"
            ).fetchone()
            if row is None or not row[0]:
                self._conn.execute(
                    "INSERT INTO pages_fts(pages_fts, rank) VALUES('secure-delete', 1)"
                )
        except sqlite3.Error as exc:
            log.debug("pastsearch: FTS5 secure-delete is not available here: %r", exc)

    @staticmethod
    def _fts_rewrite(conn: sqlite3.Connection) -> None:
        """Merge the whole full-text index into one new segment, inside the caller's transaction.

        The old segments, which still hold the words of deleted rows, are
        deleted by the merge and zeroed by ``PRAGMA secure_delete``. This is
        what removes a purged page's words on a SQLite without FTS5's own
        secure delete, and it costs a rewrite of the index, so it runs only
        after a purge that removed pages.
        """
        conn.execute("INSERT INTO pages_fts(pages_fts) VALUES('optimize')")

    def _truncate_wal(self) -> None:
        """Checkpoint the write-ahead log and cut it to 0 bytes; never raises.

        ``secure_delete`` zeroes deleted rows in the database file, but the
        WAL keeps the old page images (with the deleted text) until it is
        overwritten. A TRUNCATE checkpoint copies every frame back and empties
        the file. It waits for readers up to the busy time-out; if it still
        cannot finish, a warning says so and the text leaves the WAL at a
        later checkpoint. Skipped inside an open transaction.
        """
        with self._lock:
            if self._closed or self._conn.in_transaction:
                return
            try:
                row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.Error as exc:
                log.warning("pastsearch: the store's WAL checkpoint failed: %r", exc)
                return
        if row is not None and row[0]:
            log.warning(
                "pastsearch: the store's WAL could not be emptied after a purge (a reader was "
                "busy); purged text stays in its -wal file until the next checkpoint"
            )

    def _replay_url(self, row: sqlite3.Row) -> str | None:
        """The local pywb link for a page with a WARC record in our day files, else the archive's own.

        A record in an external file (``@<root>/...``) is not in pywb's
        collection, which indexes ``warc_root``, so it keeps the archive's link.
        """
        path = row["warc_path"]
        if self.cfg.pywb_url and path and not str(path).startswith(_EXTERNAL_PREFIX):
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

        Only a page whose bytes are in a WARC record counts (one of the store's
        day files, or an external WARC or ARC file indexed in place): a
        text-only row that carries an archive's digest (a search snippet) must
        not stop the fetch of the body itself.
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
        found = self._find_capture(url, capture_ts)
        return None if found is None else self._page(found[0], sighting=found[1])

    def find_capture_id(self, url: str, capture_ts: object = None) -> tuple[int, Page] | None:
        """``find_capture``, with the row id that ``get_text(id)`` reads: ``(page id, Page)``.

        The Page is exactly the one ``find_capture`` returns. For a sighting
        (the same bytes seen at another URL or time) the id is that of the
        page row holding the bytes, so its text and WARC record are reached
        the same way. None when no capture of ``url`` is stored.
        """
        found = self._find_capture(url, capture_ts)
        if found is None:
            return None
        row, seen = found
        return int(row["id"]), self._page(row, sighting=seen)

    def _find_capture(
        self, url: str, capture_ts: object
    ) -> tuple[sqlite3.Row, _Sighting | None] | None:
        """The page row and sighting (None: the row's own capture) ``find_capture`` picks."""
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
        return row, seen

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
        ask_id: int | None = None,
        input_id: str | None = None,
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

        The question is never written into the WARC record or onto the row.
        ``ask_id`` links the row (or the new sighting) to an ask already
        recorded with ``asks.record``; an id that is not, or no longer, on
        record links nothing. Without ``ask_id``, a ``question`` is recorded
        as a new ask (when the retention allows) and linked; a caller that
        stores several pages for one question should record it once and pass
        ``ask_id``. A page row keeps the first ask it was linked to.

        ``input_id`` names the declared input (``inputs.register``) the page
        came from; an id that is not registered (or not text) raises
        ``ValueError`` before anything is written. A new row stores it; a call
        that only records a sighting of a stored payload keeps the existing
        row's ``input_id``, and a completed text-only row keeps its own if it
        had one.
        """
        return self._put_page(
            page,
            text,
            raw=raw,
            external=None,
            http_status=http_status,
            http_headers=http_headers,
            outlinks=outlinks,
            blogroll=blogroll,
            question=question,
            ask_id=ask_id,
            depth=depth,
            useful=useful,
            input_id=input_id,
        )

    def add_indexed_page(
        self,
        page: Page,
        text: str,
        *,
        root_id: int,
        rel_path: str | os.PathLike[str],
        offset: int,
        outlinks: Iterable[str] = (),
        blogroll: Iterable[str] = (),
        depth: int = 0,
        input_id: str | None = None,
    ) -> tuple[int, bool]:
        """Store a page whose record lies in an external WARC or ARC file; ``(page id, created)``.

        Nothing is copied and no WARC record is written: the row's
        ``warc_path`` is ``@<root_id>/<rel_path>`` (with forward slashes) and
        its ``warc_offset`` is ``offset``, so ``read_warc_record`` reads the
        record from the operator's own file. The digest, sighting and dating
        rules are those of ``add_page`` with a body: a known payload becomes a
        sighting, and a text-only row with the same digest is completed.

        ``root_id`` must be a root registered with ``register_warc_root`` that
        is still inside ``cfg.external_warc_roots``; ``rel_path`` must stay
        below it (no ``..``, no absolute path, no drive); ``offset`` must be a
        whole number >= 0; and ``page.capture_ts`` must be readable, because a
        record in such a file always carries its capture time and "now" would
        be a false one. ``input_id`` follows the rules of ``add_page``: it
        must be a registered input, and a sighting keeps the existing row's.
        Anything else raises ``ValueError``, and nothing is written.
        """
        root = _whole_number(root_id, "root_id")
        rel = _safe_rel(rel_path, "rel_path")
        where = _whole_number(offset, "offset")
        if where < 0:
            raise ValueError(f"offset must be >= 0, got {where}")
        if not page.capture_ts or to_iso(page.capture_ts) is None:  # type: ignore[arg-type]
            raise ValueError(
                "add_indexed_page: a record from a WARC or ARC file needs a readable "
                f"capture_ts, got {page.capture_ts!r}"
            )
        return self._put_page(
            page,
            text,
            raw=None,
            external=_External(root_id=root, rel=rel.as_posix(), offset=where),
            http_status=200,
            http_headers=None,
            outlinks=outlinks,
            blogroll=blogroll,
            question=None,
            ask_id=None,
            depth=depth,
            useful=None,
            input_id=input_id,
        )

    def _put_page(
        self,
        page: Page,
        text: str,
        *,
        raw: bytes | None,
        external: _External | None,
        http_status: int,
        http_headers: list[tuple[str, str]] | None,
        outlinks: Iterable[str],
        blogroll: Iterable[str],
        question: str | None,
        ask_id: int | None,
        depth: int,
        useful: float | None,
        input_id: str | None,
    ) -> tuple[int, bool]:
        """The one write path of ``add_page`` and ``add_indexed_page`` (see those)."""
        if input_id is not None and not isinstance(input_id, str):
            raise ValueError(f"input_id must be text or None, got {type(input_id).__name__}")
        if question is not None or ask_id is not None:
            self._keep_asks_fresh()  # an expired ask is never linked
        now = self._now()
        body_text = text or ""
        has_body = raw is not None or external is not None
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
        wanted_ask = None if ask_id is None else _whole_number(ask_id, "ask_id")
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
                if input_id is not None and (
                    conn.execute("SELECT 1 FROM inputs WHERE id = ?", (input_id,)).fetchone()
                    is None
                ):
                    raise ValueError(
                        f"input {input_id!r} is not declared; register it with "
                        "store.inputs.register first"
                    )
                if external is not None:
                    self._root_folder(conn, external.root_id)  # known and still configured
                ask = self._link_ask(conn, asked, wanted_ask, now)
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
                upgrade = existing is not None and has_body and existing["warc_path"] is None
                if existing is not None and not upgrade:
                    self._record_sighting(
                        conn, existing, page.url, key, capture, page.source, page.replay_url,
                        ask, added_at,
                    )  # fmt: skip
                    result = (int(existing["id"]), False)
                else:
                    warc_path: str | None = None
                    warc_offset: int | None = None
                    if raw is not None:
                        appended = self._append_warc(
                            conn,
                            page=page,
                            raw=raw,
                            capture=capture or to_iso(now) or "",
                            http_status=http_status,
                            http_headers=http_headers,
                            now=now,
                        )
                        warc_path, warc_offset = appended.rel, appended.offset
                    elif external is not None:
                        warc_path, warc_offset = external.warc_path, external.offset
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
                        warc_path,
                        warc_offset,
                    )
                    if upgrade:
                        assert existing is not None
                        page_id = int(existing["id"])
                        conn.execute(
                            "UPDATE pages SET url = ?, url_key = ?, host = ?, "
                            "title = coalesce(?, title), text = ?, capture_ts = ?, dateline = ?, "
                            "date_basis = ?, digest = ?, source = ?, warc_path = ?, "
                            "warc_offset = ?, ask_id = coalesce(ask_id, ?), "
                            "origin_replay_url = coalesce(?, origin_replay_url), "
                            "input_id = coalesce(input_id, ?) WHERE id = ?",
                            (*values, ask, page.replay_url, input_id, page_id),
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
                            "added_at, depth, seeded, useful, origin_replay_url, ask_id, "
                            "input_id) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                            (
                                *values,
                                added_at,
                                depth_value,
                                useful_value,
                                page.replay_url,
                                ask,
                                input_id,
                            ),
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

    def _insert_ask(
        self, conn: sqlite3.Connection, question: str, tool: str | None, now: datetime
    ) -> int:
        """Insert one ask (inside the caller's transaction); returns its id."""
        cursor = conn.execute(
            "INSERT INTO asks(asked_at, tool, question) VALUES (?, ?, ?)",
            (to_iso(now), tool, question),
        )
        return int(cursor.lastrowid or 0)

    def _link_ask(
        self, conn: sqlite3.Connection, question: str | None, ask_id: int | None, now: datetime
    ) -> int | None:
        """The ask a new row points at: ``ask_id`` if on record, else a newly recorded question."""
        if ask_id is not None:
            found = conn.execute("SELECT 1 FROM asks WHERE id = ?", (ask_id,)).fetchone()
            return ask_id if found else None
        if question and self.asks.retention_days > 0:
            return self._insert_ask(conn, question, None, now)
        return None

    @staticmethod
    def _record_sighting(
        conn: sqlite3.Connection,
        existing: Mapping[str, Any] | sqlite3.Row,
        url: str,
        key: str,
        capture: str | None,
        source: str,
        replay_url: str | None,
        ask_id: int | None,
        added_at: str | None,
    ) -> None:
        """Note that a stored payload was also seen at ``url`` and ``capture``."""
        if not key or (key == existing["url_key"] and capture == existing["capture_ts"]):
            return  # the row's own capture
        conn.execute(
            "INSERT OR IGNORE INTO captures(page_id, url, url_key, capture_ts, source, "
            "origin_replay_url, added_at, ask_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(existing["id"]), url, key, capture, source, replay_url, added_at, ask_id),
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
        now: datetime,
    ) -> _Append:
        """Append one response record (its own gzip member) to today's day file for the source.

        Must run inside the write transaction: that lock is what keeps two
        processes from appending to the same file at once. The file is first
        cut back to its committed length (kept in ``meta`` in the same
        transaction), so a record torn by a crash or a kill, or written but
        never committed, never sits between two good ones. The record carries
        no question: it takes no question argument at all.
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
        ``cfg.warc_root`` and may not leave it. An absolute path is read only
        when it lies under ``cfg.warc_root`` or under a folder of
        ``cfg.external_warc_roots`` (``..`` is resolved first); any other
        absolute path raises ``StoredRecordUnreadable``, so a path that
        reaches this method can never read a file outside the roots.
        The check is on the path as written, not on where links lead, so a
        source folder that is a symlink (or a junction) to another disk works.

        ``@<root id>/<relative path>`` (an indexed external file) is resolved
        through the registered roots: the relative part may not leave the root
        (``..``, an absolute path or a drive raise ``ValueError``), an unknown
        root or one no longer inside ``cfg.external_warc_roots`` raises
        ``StoredRecordUnreadable`` (a ``ValueError`` of kind ``internal``
        whose message names no folder), and a root whose folder has gone
        raises ``ExternalRootMissing``. No record at the offset raises
        ``StoredRecordUnreadable`` too. WARC and ARC records are both read.
        """
        text = os.fspath(warc_path)
        if not isinstance(text, str):
            raise ValueError(f"a WARC path must be text, got {warc_path!r}")
        if text.startswith(_EXTERNAL_PREFIX):
            path = self._external_file(text)
        elif Path(text).is_absolute():
            path = _absolute(text, "WARC path")
            if not (_is_within(path, _absolute(self.cfg.warc_root, "warc_root"))
                    or self._configured_root(path)):  # fmt: skip
                # The folder is not named: this text can reach a caller (envelope).
                raise StoredRecordUnreadable(
                    "that WARC path lies outside warc_root and every external WARC root",
                    path=str(path),
                )
        else:
            rel = _safe_rel(text, "WARC path")
            path = self.cfg.warc_root.joinpath(*rel.parts)
        return read_warc_record_at(path, int(warc_offset))

    # ------------------------------------------------------- external roots

    def _configured_root(self, folder: Path) -> bool:
        """True when ``folder`` is one of ``cfg.external_warc_roots`` or lies inside one."""
        return any(
            _is_within(folder, _absolute(root, "external_warc_roots entry"))
            for root in self.cfg.external_warc_roots
        )

    def _root_folder(self, conn: sqlite3.Connection, root_id: int) -> Path:
        """The folder of a registered root that is still configured; ValueError otherwise."""
        row = conn.execute("SELECT path FROM warc_roots WHERE id = ?", (root_id,)).fetchone()
        if row is None:
            raise StoredRecordUnreadable(f"no external WARC root is registered as @{root_id}")
        folder = Path(row[0])
        if not self._configured_root(folder):
            # The folder is not named: this text can reach a caller (envelope).
            raise StoredRecordUnreadable(
                f"external WARC root @{root_id} is no longer inside cfg.external_warc_roots",
                path=str(folder),
            )
        return folder

    def _external_file(self, warc_path: str) -> Path:
        """The file an ``@<root id>/<relative path>`` names (see ``read_warc_record``)."""
        found = _EXTERNAL_RE.fullmatch(warc_path)
        if found is None:
            raise ValueError(f"not an external WARC path (@<root id>/<path>): {warc_path!r}")
        rel = _safe_rel(found.group(2), "external WARC path")
        root_id = int(found.group(1))
        if root_id > _MAX_ROWID:  # larger than any row id SQLite can hold
            raise StoredRecordUnreadable("no external WARC root is registered under that id")
        with self._lock:
            folder = self._root_folder(self._conn, root_id)
        if not folder.is_dir():
            raise ExternalRootMissing(
                f"the folder of external WARC root @{found.group(1)} is gone: {folder} "
                "(an unplugged disk or a moved folder?); its pages stay searchable, but "
                "their records cannot be read until it is back"
            )
        return folder.joinpath(*rel.parts)

    def register_warc_root(self, path: str | os.PathLike[str]) -> int:
        """Record a folder of WARC or ARC files to index in place; returns its root id.

        The folder must exist and be one of ``cfg.external_warc_roots`` or lie
        inside one (compared as written, ``..`` collapsed, links not followed),
        else ``ValueError``. Registering the same folder again returns the same
        id. Nothing in the folder is read, copied or changed.
        """
        folder = _absolute(path, "an external WARC root")
        if not self._configured_root(folder):
            raise ValueError(
                f"{folder} is not inside any of cfg.external_warc_roots; add it to the "
                "configuration first"
            )
        if not folder.is_dir():
            raise ValueError(f"external WARC root is not a folder: {folder}")
        wanted = os.path.normcase(str(folder))
        with self._tx() as conn:
            for row in conn.execute("SELECT id, path FROM warc_roots"):
                if os.path.normcase(str(row["path"])) == wanted:
                    return int(row["id"])
            cursor = conn.execute(
                "INSERT INTO warc_roots(path, added_at) VALUES (?, ?)",
                (str(folder), to_iso(self._now())),
            )
            return int(cursor.lastrowid or 0)

    def warc_roots(self) -> list[dict[str, Any]]:
        """The registered external roots: ``dict(id, path, added_at, present, pages)`` each.

        ``present`` says whether the folder is there now; ``pages`` counts the
        page rows whose record lies under the root.
        """
        rows = self._query("SELECT id, path, added_at FROM warc_roots ORDER BY id")
        out: list[dict[str, Any]] = []
        for row in rows:
            prefix = f"{_EXTERNAL_PREFIX}{int(row['id'])}/"
            pages = self._query(
                "SELECT COUNT(*) AS n FROM pages WHERE substr(warc_path, 1, ?) = ?",
                (len(prefix), prefix),
            )
            out.append(
                {
                    "id": int(row["id"]),
                    "path": row["path"],
                    "added_at": row["added_at"],
                    "present": Path(row["path"]).is_dir(),
                    "pages": int(pages[0]["n"]),
                }
            )
        return out

    def locate(self, digest: str | None) -> dict[str, Any] | None:
        """Where the page with this digest lives: ``dict(id, warc_path, warc_offset)``, or None.

        ``Page`` carries the digest but not the row id, so this is how a caller
        holding a Page (from ``find_capture`` or ``search_fts``) reaches its
        text (``get_text(id)``) and its WARC record (``read_warc_record``).
        ``warc_path`` and ``warc_offset`` are None for a text-only page; for a
        page indexed in place, ``warc_path`` is ``@<root id>/<relative path>``,
        which ``read_warc_record`` resolves.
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

    def page_info(self, page_id: int) -> dict[str, Any] | None:
        """What is on record about one page row, or None when there is no such row.

        ``dict(id, url, capture_ts, dateline, source, digest, added_at,
        input_id, has_record)``: the row's own URL and capture (not a
        sighting's), the time the row was stored (``added_at``, which
        ``ExclusionLedger.needs_recheck`` reads), the declared input it came
        from (None when none), and whether its bytes are in a WARC or ARC
        record (``has_record``). Never the text and never a question. A
        ``page_id`` that is not a whole number raises ``ValueError``.
        """
        wanted = _whole_number(page_id, "page_id")
        rows = self._query(
            "SELECT id, url, capture_ts, dateline, source, digest, added_at, input_id, warc_path "
            "FROM pages WHERE id = ?",
            (wanted,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "id": int(row["id"]),
            "url": row["url"],
            "capture_ts": row["capture_ts"],
            "dateline": row["dateline"],
            "source": row["source"],
            "digest": row["digest"],
            "added_at": row["added_at"],
            "input_id": row["input_id"],
            "has_record": row["warc_path"] is not None,
        }

    def held_captures(self, url: str, source: str = "wayback") -> list[dict[str, str]]:
        """Every stored capture of ``url`` (by ``url_key``) that came from ``source``, oldest first.

        Page rows and sightings both count: ``[{"url": ..., "capture_ts": iso}]``
        with each one's own stored URL and capture time, once per distinct
        pair. A capture with no capture time is left out (there is no time to
        hold). This is the shape ``ExclusionLedger.observe_cdx(held=)`` reads.
        A ``url`` with no host gives []; a ``url`` that is not text or a
        ``source`` not in ``models.SOURCES`` raises ``ValueError``.
        """
        if not isinstance(url, str):
            raise ValueError(f"url must be text, got {type(url).__name__}")
        if not isinstance(source, str) or source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}, got {source!r}")
        key = url_key(url)
        if not key:
            return []
        rows = self._query(
            "SELECT url, capture_ts FROM pages "
            "WHERE url_key = ? AND source = ? AND capture_ts IS NOT NULL "
            "UNION "
            "SELECT url, capture_ts FROM captures "
            "WHERE url_key = ? AND source = ? AND capture_ts IS NOT NULL "
            "ORDER BY capture_ts, url",
            (key, source, key, source),
        )
        return [{"url": str(row["url"]), "capture_ts": str(row["capture_ts"])} for row in rows]

    def purge(self, match: Callable[[str, str | None], bool]) -> dict[str, int]:
        """Delete every stored row ``match(url, capture_ts)`` is true for; returns the counts.

        A page row is purged when its own URL and capture time match: its
        row, its full-text entry, its links and all its sightings go with it.
        Its words leave the full-text index too: the index is rewritten after
        a purge that removed a page, so no older part of it keeps them.
        A sighting (the same bytes at another URL or time) that matches on its
        own is purged alone, and the page it belongs to stays. ``capture_ts``
        is the stored ISO-8601 text, or None. After a purge no read method
        (``search_fts``, ``find_capture``, ``get_page``, ``get_text``,
        ``links_for``, ``locate``, ``has_digest``, ``stats``, ...) returns the
        purged rows.

        Rows that only name a URL go too, so nothing the store holds still
        points at it: link rows of pages that stay (an outlink or a blogroll
        entry naming a matching address, asked as ``match(url, None)`` and
        counted under ``links``), frontier queue rows (with any question on them) whose
        URL matches, asked as ``match(url, None)`` because a queued URL has no
        capture yet, and cached remote answers (``cache_get``) whose key or
        JSON holds an ``http(s)://`` address that matches, also asked with
        None (a cached answer is cheap to fetch again; a missed one would keep
        serving the excluded address), and rows of the answers log
        (``answers``) whose URL matches, asked with None too, so a trail can
        never lead back to it. Answers rows are not counted in the report.

        Returns ``dict(pages, captures, links, warc_records_orphaned, queue,
        cache_rows)``. The WARC bytes are not removed: each record stays in
        its gzip day file (rewriting a day file would move every offset after
        it and break pywb's index), but nothing points at it any more;
        ``warc_records_orphaned`` counts those records. A purged row whose
        record lies in an external file is not counted there, because that
        file belongs to the operator's collection and is never touched.

        Everything happens in one write transaction: if ``match`` raises,
        nothing is deleted and the exception propagates. Afterwards the
        write-ahead log is emptied (see ``Asks.purge``). ``match`` must not
        write to the store. A ``match`` that is not callable raises ``ValueError``.
        """
        if not callable(match):
            raise ValueError("purge: match must be a callable (url, capture_ts) -> bool")
        counts = {
            "pages": 0,
            "captures": 0,
            "links": 0,
            "warc_records_orphaned": 0,
            "queue": 0,
            "cache_rows": 0,
        }
        with self._tx() as conn:
            doomed: list[int] = []
            orphaned = 0
            for row in conn.execute("SELECT id, url, capture_ts, warc_path FROM pages ORDER BY id"):
                if match(row["url"], row["capture_ts"]):
                    doomed.append(int(row["id"]))
                    path = row["warc_path"]
                    if path and not str(path).startswith(_EXTERNAL_PREFIX):
                        orphaned += 1
            gone = set(doomed)
            sightings: list[int] = []
            for row in conn.execute(
                "SELECT rowid, page_id, url, capture_ts FROM captures ORDER BY rowid"
            ):
                if int(row["page_id"]) not in gone and match(row["url"], row["capture_ts"]):
                    sightings.append(int(row["rowid"]))
            for start in range(0, len(doomed), _CHUNK):
                chunk = doomed[start : start + _CHUNK]
                marks = ",".join("?" * len(chunk))
                counts["links"] += conn.execute(
                    f"DELETE FROM links WHERE page_id IN ({marks})", chunk
                ).rowcount
                counts["captures"] += conn.execute(
                    f"DELETE FROM captures WHERE page_id IN ({marks})", chunk
                ).rowcount
                # The pages_fts_ad trigger removes each row's full-text entry.
                counts["pages"] += conn.execute(
                    f"DELETE FROM pages WHERE id IN ({marks})", chunk
                ).rowcount
            for start in range(0, len(sightings), _CHUNK):
                chunk = sightings[start : start + _CHUNK]
                marks = ",".join("?" * len(chunk))
                counts["captures"] += conn.execute(
                    f"DELETE FROM captures WHERE rowid IN ({marks})", chunk
                ).rowcount
            # Links of pages that stay but name a matching address: the snowball
            # and links_for would hand the address on.
            named = [
                int(row["rowid"])
                for row in conn.execute("SELECT rowid, url FROM links ORDER BY rowid").fetchall()
                if match(row["url"], None)
            ]
            for start in range(0, len(named), _CHUNK):
                chunk = named[start : start + _CHUNK]
                marks = ",".join("?" * len(chunk))
                counts["links"] += conn.execute(
                    f"DELETE FROM links WHERE rowid IN ({marks})", chunk
                ).rowcount
            if counts["pages"]:
                # No word of a purged page may stay in the full-text index.
                self._fts_rewrite(conn)
            counts["warc_records_orphaned"] = orphaned
            queued = [
                str(row["url"])
                for row in conn.execute("SELECT url FROM queue ORDER BY rowid").fetchall()
                if match(row["url"], None)
            ]
            cached = [
                str(row["query_key"])
                for row in conn.execute(
                    "SELECT query_key, json FROM cdx_cache ORDER BY query_key"
                ).fetchall()
                if any(match(url, None) for url in _addresses_in(row["query_key"], row["json"]))
            ]
            for table, column, doomed_keys, name in (
                ("queue", "url", queued, "queue"),
                ("cdx_cache", "query_key", cached, "cache_rows"),
            ):
                for start in range(0, len(doomed_keys), _CHUNK):
                    chunk = doomed_keys[start : start + _CHUNK]
                    marks = ",".join("?" * len(chunk))
                    counts[name] += conn.execute(
                        f"DELETE FROM {table} WHERE {column} IN ({marks})", chunk
                    ).rowcount
            # The answers log only names URLs; its rows are deleted but not reported,
            # because the report's keys are fixed.
            answered = [
                int(row["rowid"])
                for row in conn.execute("SELECT rowid, url FROM answers ORDER BY rowid").fetchall()
                if match(row["url"], None)
            ]
            for start in range(0, len(answered), _CHUNK):
                chunk = answered[start : start + _CHUNK]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM answers WHERE rowid IN ({marks})", chunk)
        if any(counts.values()):
            self._truncate_wal()
        return counts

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
        return [page for _, page in self.search_fts_ids(query, limit, date_from, date_to)]

    def search_fts_ids(
        self,
        query: str,
        limit: int = 30,
        date_from: object = None,
        date_to: object = None,
    ) -> list[tuple[int, Page]]:
        """``search_fts``, with each Page's row id: ``[(page id, Page)]``.

        The same order, the same Page values and the same errors as
        ``search_fts``; the id is the one ``get_text``, ``page_info`` and
        ``links_for`` read (for a Page that reports an earlier sighting, the
        id of the row holding the bytes).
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
        out: list[tuple[int, Page]] = []
        for row in rows:
            snippet = (row["snip"] or "").strip() or (row["head"] or "").strip() or None
            page = self._page(
                row,
                snippet=snippet,
                relevance=-float(row["score"]),
                sighting=_earliest(row, sightings.get(int(row["id"]), [])),
            )
            out.append((int(row["id"]), page))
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

        The question follows the asks retention: it is not stored at all when
        ``cfg.asks_retention_days`` is 0, and ``asks.purge`` clears it from
        rows added before its cut-off.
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
        asked = (_one_line(question) or None) if self.asks.retention_days > 0 else None
        if asked is not None:
            self._keep_asks_fresh()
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
        """The waiting URLs, highest score first, then the oldest; their state is not changed.

        ``question`` is None once the row is older than the asks retention,
        even before the hourly purge has cleared it.
        """
        if limit <= 0:
            return []
        self._keep_asks_fresh()
        kept = self._kept_window()
        after, until = kept if kept is not None else ("9999", "")  # retention 0: no question
        rows = self._query(
            "SELECT url, host, reason, score, depth, added_at, state, when_ts, "
            "CASE WHEN added_at > ? AND added_at <= ? THEN question END AS question, note "
            "FROM queue WHERE state = 'queued' ORDER BY score DESC, added_at, rowid LIMIT ?",
            (after, until, int(limit)),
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

    def budget_spend(
        self,
        cdx_rows: int = 0,
        fetches: int = 0,
        day: object = None,
        *,
        wayback_requests: int = 0,
    ) -> None:
        """Add to the spend for a UTC day (today by default).

        ``cdx_rows`` and ``fetches`` are the worker's spend; ``wayback_requests``
        counts every request sent to the Archive that day (CDX, timemap and
        page fetches, from tools and worker together), against
        ``cfg.daily_wayback_requests``. A negative or non-integer amount, or an
        unreadable day, raises ``ValueError``.
        """
        amounts = [
            _whole_number(value, f"budget_spend: {name}")
            for name, value in (
                ("cdx_rows", cdx_rows),
                ("fetches", fetches),
                ("wayback_requests", wayback_requests),
            )
        ]
        if any(amount < 0 for amount in amounts):
            raise ValueError("budget_spend: amounts must not be negative")
        key = _day_text(day, self._now())
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO budget(day, cdx_rows, fetches, wayback_requests) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET cdx_rows = cdx_rows + excluded.cdx_rows, "
                "fetches = fetches + excluded.fetches, "
                "wayback_requests = wayback_requests + excluded.wayback_requests",
                (key, *amounts),
            )

    def budget_remaining(self, day: object = None) -> dict[str, int]:
        """What is left of the daily limits for a UTC day (today by default); never negative.

        ``dict(cdx_rows, fetches, wayback_requests)``: each configured daily
        limit (``daily_cdx_rows``, ``daily_fetches``, ``daily_wayback_requests``)
        minus that day's spend, at least 0.
        """
        key = _day_text(day, self._now())
        rows = self._query(
            "SELECT cdx_rows, fetches, wayback_requests FROM budget WHERE day = ?", (key,)
        )
        used = dict(rows[0]) if rows else {}
        limits = {
            "cdx_rows": int(self.cfg.daily_cdx_rows),
            "fetches": int(self.cfg.daily_fetches),
            "wayback_requests": int(self.cfg.daily_wayback_requests),
        }
        return {name: max(0, limit - int(used.get(name) or 0)) for name, limit in limits.items()}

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

    def meta_max(self, key: str, value: int) -> int:
        """Raise the whole number stored under ``key`` to ``value`` if it is lower; returns it.

        Read and written in one transaction, so two processes never lower it.
        A stored value that is not a whole number counts as 0. A ``value``
        that is not a whole number >= 0 (a bool, a float, text) raises
        ``ValueError``. Used for floors that must never go down, such as the
        number of entries the exclusion ledger is known to hold.
        """
        number = _whole_number(value, f"meta_max: {key}")
        if number < 0:
            raise ValueError(f"meta_max: {key} must be >= 0, got {number}")
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            try:
                held = json.loads(row["value"]) if row is not None and row["value"] else 0
            except ValueError:
                held = 0
            if isinstance(held, bool) or not isinstance(held, int):
                held = 0
            if number > held:
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    (key, json.dumps(number)),
                )
                held = number
            return held

    # ----------------------------------------------------------------- stats

    def stats(self) -> dict[str, Any]:
        """Sizes for ``health()``: pages, hosts, WARC and database bytes, cache rows, queue counts.

        ``pages`` counts every page row; ``external_pages`` counts those whose
        record lies in an external file (indexed in place), ``external_roots``
        the registered roots and ``external_roots_missing`` those whose folder
        is gone now. ``warc_bytes`` counts only the store's own day files under
        ``cfg.warc_root``. ``asks`` is how many questions are on record (never
        their text). A missing external folder never makes this fail.
        """
        with self._lock:
            pages = int(self._query("SELECT COUNT(*) AS n FROM pages")[0]["n"])
            hosts = int(self._query("SELECT COUNT(DISTINCT host) AS n FROM pages")[0]["n"])
            cache_rows = int(self._query("SELECT COUNT(*) AS n FROM cdx_cache")[0]["n"])
            external_pages = int(
                self._query(
                    "SELECT COUNT(*) AS n FROM pages WHERE substr(warc_path, 1, 1) = ?",
                    (_EXTERNAL_PREFIX,),
                )[0]["n"]
            )
            roots = [str(r["path"]) for r in self._query("SELECT path FROM warc_roots")]
            asks = self.asks.count()
            queue = self.queue_counts()
        missing = sum(1 for root in roots if not Path(root).is_dir())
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
            "external_pages": external_pages,
            "external_roots": len(roots),
            "external_roots_missing": missing,
            "asks": asks,
        }
