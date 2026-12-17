"""Common Crawl: find a page in one crawl's URL index and read its record (contract 8.2).

Common Crawl publishes one URL index per crawl, listed in ``collinfo.json``,
and keeps the records themselves in large WARC (and, for the early crawls,
ARC) files that are read one record at a time with an HTTP ``Range`` request.
This module does exactly three kinds of request, all through ``Net.get`` with
kind ``other``:

``collinfo()``
    ``https://index.commoncrawl.org/collinfo.json``, cached for 7 days in the
    store. Only crawls listed there are ever queried, and only through a
    ``cdx-api`` address on ``index.commoncrawl.org``: an answer can never
    point this client at another host.
``lookup(url, when)``
    One request to the index of one crawl: the crawl whose start date is
    nearest ``when`` (the newest when ``when`` is None).
``fetch_record(row)``
    One ``Range`` request (the end is inclusive, ``bytes=O-(O+L-1)``) to
    ``https://data.commoncrawl.org/<filename>``, read with warcio
    (``arc2warc=True``, so the ARC files of the early crawls read like WARC).

Manners (BUILD2_NOTES decision 13, BRIEF_CORRECTIONS): one request at a time
from one process (a module-level lock is held around every request; the pace
is the ``Net``'s shared bucket of the two Common Crawl hosts, and the daily
limit is the ``Net``'s ``commoncrawl`` counter). A 403 or a 503 is a back-off
signal: both hosts are held for an hour, and for a day after a second one in
the same UTC day; the count is kept in the store, so it outlives a restart.

This module must never retry, never open an answer budget, never send to a
host other than the two Common Crawl hosts, and never redistribute what it
reads (``data/sources.json``: Common Crawl text is not redistributable).
"""

from __future__ import annotations

import io
import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from warcio.archiveiterator import ArchiveIterator

from pastsearch.net import NetError, RateLimited
from pastsearch.util import DateLike, host_of, parse_date, to_iso, to_ts14

if TYPE_CHECKING:
    import httpx

    from pastsearch.config import Config
    from pastsearch.net import Net
    from pastsearch.store import Store

__all__ = [
    "BACKOFF_KEY",
    "COLLINFO_CACHE_KEY",
    "COLLINFO_TTL_DAYS",
    "COLLINFO_URL",
    "DATA_HOST",
    "DATA_URL",
    "FIRST_HOLD_S",
    "INDEX_HOST",
    "INDEX_PREFIX",
    "MAX_LOOKUP_LIMIT",
    "REPEAT_HOLD_S",
    "CcRecord",
    "CcRow",
    "CommonCrawl",
    "crawl_start",
]

COLLINFO_URL = "https://index.commoncrawl.org/collinfo.json"
DATA_URL = "https://data.commoncrawl.org/"
INDEX_HOST = "index.commoncrawl.org"
DATA_HOST = "data.commoncrawl.org"
# Every crawl's ``cdx-api`` must start with this, or the crawl is dropped.
INDEX_PREFIX = "https://index.commoncrawl.org/"

# The store keys: the cached crawl list, and the back-off count of one UTC day.
COLLINFO_CACHE_KEY = "cc:collinfo"
COLLINFO_TTL_DAYS = 7.0
BACKOFF_KEY = "cc_backoff:{day}"

# A 403 or 503 holds both hosts this long; a second one in the same UTC day, a day.
FIRST_HOLD_S = 3600.0
REPEAT_HOLD_S = 86400.0

MAX_LOOKUP_LIMIT = 50

# Held around every request this module sends: Common Crawl never sees two at once
# from one process (contract 8.2). Looked up at call time, so a test can watch it.
_REQUEST_LOCK = threading.Lock()

_WEEKLY_ID_RE = re.compile(r"^CC-MAIN-(\d{4})-(\d{2})$")
_YEARS_ID_RE = re.compile(r"^CC-MAIN-(\d{4})-(\d{4})$")
_YEAR_ID_RE = re.compile(r"^CC-MAIN-(\d{4})$")
# A data file name as the index gives it (crawl-data/CC-MAIN-.../warc/....warc.gz):
# a relative path of plain characters, never absolute, never climbing.
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/]*$")
_NOTHING = frozenset({"", "-"})


# ------------------------------------------------------------------ the rows


def _text(value: object) -> str | None:
    """A non-empty string field, or None ("-" and "" count as missing)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return None if text in _NOTHING else text


def _whole(value: object) -> int | None:
    """A whole number given as an int or as digits; None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def _is_web_url(url: object) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        scheme = urlsplit(url.strip()).scheme.lower()
    except ValueError:
        return False
    return scheme in ("http", "https") and bool(host_of(url))


@dataclass(frozen=True)
class CcRow:
    """One line of a crawl's URL index: where one capture's record lies.

    Built from one NDJSON line ``{"urlkey", "timestamp", "url", "mime",
    "status", "digest", "length", "offset", "filename"}`` by ``from_json``.
    ``timestamp`` is 14 digits, ``length`` and ``offset`` are whole numbers
    (the index gives them as digits), ``filename`` is the record's file below
    ``DATA_URL``, and ``crawl`` is the collinfo id of the crawl queried.
    ``mime``, ``status`` and ``digest`` are None when missing or ``"-"``.
    """

    urlkey: str
    timestamp: str
    url: str
    mime: str | None
    status: str | None
    digest: str | None
    length: int
    offset: int
    filename: str
    crawl: str

    @property
    def capture_ts(self) -> str | None:
        """The capture time as ISO-8601 (``util.to_iso``)."""
        return to_iso(self.timestamp)

    @classmethod
    def from_json(cls, obj: object, crawl: str) -> CcRow | None:
        """The row of one parsed index line, or None when the line cannot be used.

        A line is dropped when it is not an object, or lacks a readable
        ``timestamp``, an http(s) ``url``, a plain relative ``filename``, a
        whole ``offset`` of at least 0 or a whole ``length`` of at least 1.
        Never raises for the line's content; ``ValueError`` for an empty
        ``crawl``.
        """
        if not isinstance(crawl, str) or not crawl.strip():
            raise ValueError("crawl must be the collinfo id of the crawl queried")
        if not isinstance(obj, Mapping):
            return None
        stamp = _text(obj.get("timestamp"))
        ts14 = to_ts14(stamp) if stamp is not None else None
        url = _text(obj.get("url"))
        filename = _text(obj.get("filename"))
        length = _whole(obj.get("length"))
        offset = _whole(obj.get("offset"))
        if (
            ts14 is None
            or url is None
            or not _is_web_url(url)
            or filename is None
            or not _FILENAME_RE.fullmatch(filename)
            or ".." in filename.split("/")
            or length is None
            or length < 1
            or offset is None
            or offset < 0
        ):
            return None
        return cls(
            urlkey=_text(obj.get("urlkey")) or "",
            timestamp=ts14,
            url=url,
            mime=_text(obj.get("mime")),
            status=_text(obj.get("status")),
            digest=_text(obj.get("digest")),
            length=length,
            offset=offset,
            filename=filename,
            crawl=crawl.strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        """Every field, plus ``capture_ts``."""
        data = asdict(self)
        data["capture_ts"] = self.capture_ts
        return data


@dataclass(frozen=True)
class CcRecord:
    """One record read from a Common Crawl data file.

    ``url`` is the record's ``WARC-Target-URI`` and ``timestamp`` its
    ``WARC-Date`` as 14 digits. ``status`` and ``headers`` are the archived
    HTTP response's; ``body`` is its payload (transfer and content encodings
    undone). ``filename``, ``offset`` and ``length`` say where it was read.
    """

    url: str
    timestamp: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    filename: str
    offset: int
    length: int


def crawl_start(crawl_id: str) -> date | None:
    """The day a crawl started, from its collinfo id; None for an id in another form.

    ``CC-MAIN-YYYY-WW`` starts on the Monday of ISO week WW of YYYY;
    ``CC-MAIN-YYYY-YYYY`` and ``CC-MAIN-YYYY`` on 1 January of the first
    YYYY. An impossible week or year gives None. Never raises.
    """
    if not isinstance(crawl_id, str):
        return None
    text = crawl_id.strip()
    try:
        weekly = _WEEKLY_ID_RE.fullmatch(text)
        if weekly:
            return date.fromisocalendar(int(weekly[1]), int(weekly[2]), 1)
        years = _YEARS_ID_RE.fullmatch(text) or _YEAR_ID_RE.fullmatch(text)
        if years:
            return date(int(years[1]), 1, 1)
    except ValueError:
        return None
    return None


def _usable_crawls(items: object) -> list[dict[str, Any]]:
    """The collinfo items this client may use: an ``id`` and a ``cdx-api`` on the index host."""
    if not isinstance(items, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        crawl_id, api = item.get("id"), item.get("cdx-api")
        if not isinstance(crawl_id, str) or not crawl_id.strip():
            continue
        if (
            not isinstance(api, str)
            or not api.startswith(INDEX_PREFIX)
            or host_of(api) != INDEX_HOST
            or any(mark in api for mark in "?#\\")
            or any(ch.isspace() for ch in api)
        ):
            continue
        kept.append(dict(item))
    return kept


def _as_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _pick_crawl(crawls: list[dict[str, Any]], target: datetime | None) -> dict[str, Any] | None:
    """The crawl whose start is nearest ``target`` (the newest when None); None when none is dated.

    Ties go to the later crawl, then to the greater id, so the choice never
    depends on the order of the list.
    """
    dated = [(start, item) for item in crawls if (start := crawl_start(item["id"])) is not None]
    if not dated:
        return None
    # Newest first; min() keeps the first of equals, so a tie goes to the later crawl.
    dated.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
    if target is None:
        return dated[0][1]
    return min(dated, key=lambda pair: abs((_as_utc(pair[0]) - target).total_seconds()))[1]


# ------------------------------------------------------------------ the client


class CommonCrawl:
    """The Common Crawl URL index and data files, through one ``Net``.

    ``net`` sends (and enforces the daily ``commoncrawl`` limit, the pace and
    the holds); ``store`` caches the crawl list and keeps the back-off count;
    ``cfg`` is the install's configuration; ``wall_clock`` (Unix seconds)
    decides the UTC day of the back-off count. Building one opens nothing
    and sends nothing.

    Every method raises what ``Net.get`` raises (``Offline``,
    ``RateLimited``, ``BudgetExhausted``, ``NetError``), ``RateLimited`` for
    a 403 or 503 (after starting the back-off), ``NetError`` for any other
    answer it cannot use, and ``ValueError`` for bad arguments. Nothing is
    ever retried, and no answer budget is ever opened (Common Crawl is not
    the Archive).
    """

    def __init__(
        self,
        net: Net,
        store: Store,
        cfg: Config,
        *,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.net = net
        self.store = store
        self.cfg = cfg
        self._wall_clock = wall_clock

    # ---------------------------------------------------------------- collinfo

    def collinfo(self) -> list[dict[str, Any]]:
        """The crawls Common Crawl lists, each a dict with at least ``id`` and ``cdx-api``.

        Cached for ``COLLINFO_TTL_DAYS`` under ``COLLINFO_CACHE_KEY``; a fresh
        cached list makes no request. An item without an ``id`` or a
        ``cdx-api``, or whose ``cdx-api`` is not an ``INDEX_PREFIX`` address,
        is dropped. Raises ``RateLimited`` after a 403 or 503 (the back-off),
        ``NetError`` for any other status or an unreadable answer, and
        whatever ``Net.get`` raises.
        """
        cached = self.store.cache_get(COLLINFO_CACHE_KEY, COLLINFO_TTL_DAYS)
        if isinstance(cached, list):
            return _usable_crawls(cached)
        response = self._get(COLLINFO_URL)
        status = response.status_code
        if status != 200:
            raise NetError(
                f"the Common Crawl collection list answered HTTP {status}", url=COLLINFO_URL
            )
        try:
            items = json.loads(response.content)
        except ValueError:
            raise NetError(
                "the Common Crawl collection list could not be read", url=COLLINFO_URL
            ) from None
        if not isinstance(items, list):
            raise NetError("the Common Crawl collection list could not be read", url=COLLINFO_URL)
        crawls = _usable_crawls(items)
        self.store.cache_put(COLLINFO_CACHE_KEY, crawls)
        return [dict(item) for item in crawls]

    # ------------------------------------------------------------------ lookup

    def lookup(self, url: str, when: DateLike = None, *, limit: int = 5) -> list[CcRow]:
        """The captures of ``url`` in the one crawl nearest ``when`` (the newest when None).

        The crawl is chosen from ``collinfo()`` by its start date
        (``crawl_start``); a crawl not listed there, or with an id in another
        form, is never queried, and no usable crawl gives ``[]`` with no index
        request. One GET of the crawl's ``cdx-api`` with the parameters
        ``url``, ``output=json`` and ``limit``. A 200 gives its NDJSON lines as
        ``CcRow`` objects (unreadable lines skipped, at most ``limit``); a 404
        gives ``[]`` (no captures). Raises ``ValueError`` for a url that is not
        http(s) with a host, an unreadable ``when`` or a ``limit`` outside
        1..``MAX_LOOKUP_LIMIT``; ``RateLimited`` after a 403 or 503;
        ``NetError`` for any other status; and whatever ``Net.get`` raises.
        """
        if not _is_web_url(url):
            raise ValueError("url must be an http(s) address with a host")
        target: datetime | None = None
        if when is not None and not (isinstance(when, str) and not when.strip()):
            target = None if isinstance(when, bool) else parse_date(when)
            if target is None:
                raise ValueError(f"when is not a readable date: {when!r}")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError(f"limit must be a whole number, got {limit!r}")
        if not 1 <= limit <= MAX_LOOKUP_LIMIT:
            raise ValueError(f"limit must be from 1 to {MAX_LOOKUP_LIMIT}, got {limit}")
        crawl = _pick_crawl(self.collinfo(), target)
        if crawl is None:
            return []
        params = [("url", url.strip()), ("output", "json"), ("limit", str(limit))]
        response = self._get(crawl["cdx-api"], params=params)
        status = response.status_code
        if status == 404:
            return []
        if status != 200:
            raise NetError(f"the Common Crawl index answered HTTP {status}", url=INDEX_PREFIX)
        rows: list[CcRow] = []
        for line in response.content.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            row = CcRow.from_json(obj, crawl["id"])
            if row is not None:
                rows.append(row)
        return rows[:limit]

    # ------------------------------------------------------------------ record

    def fetch_record(self, row: CcRow) -> CcRecord:
        """The record ``row`` points at, read with one ``Range`` request.

        GET ``DATA_URL + row.filename`` with ``Range: bytes=O-(O+L-1)`` (the
        end is inclusive). A 206 is read; a 200 only when its body is exactly
        ``row.length`` bytes (a whole file is refused). The first record of
        the body, read with ``ArchiveIterator(arc2warc=True)``, gives the
        result. Raises ``ValueError`` when ``row`` is not a ``CcRow``,
        ``RateLimited`` after a 403 or 503, ``NetError`` for any other answer
        or a body with no readable record, and whatever ``Net.get`` raises.
        """
        if not isinstance(row, CcRow):
            raise ValueError(f"fetch_record needs a CcRow, got {type(row).__name__}")
        first, last = row.offset, row.offset + row.length - 1
        response = self._get(DATA_URL + row.filename, headers={"Range": f"bytes={first}-{last}"})
        status = response.status_code
        body = response.content
        if status == 200 and len(body) != row.length:
            raise NetError(
                "Common Crawl sent a whole file instead of the record asked for", url=DATA_URL
            )
        if status not in (200, 206):
            raise NetError(f"Common Crawl answered HTTP {status}", url=DATA_URL)
        return _read_record(body, row)

    # ---------------------------------------------------------------- plumbing

    def _get(
        self,
        url: str,
        *,
        params: list[tuple[str, str]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """One GET, alone (the module lock); a 403 or 503 starts the back-off and raises."""
        with _REQUEST_LOCK:
            # httpx takes the parameters as pairs too, which keeps their order.
            response = self.net.get(url, params=params, headers=headers, kind="other")  # type: ignore[arg-type]
            if response.status_code in (403, 503):
                self._back_off(response.status_code)
        return response

    def _back_off(self, code: int) -> NoReturn:
        """Count the signal for today, hold both hosts (1 h, then 24 h) and raise ``RateLimited``."""
        day = datetime.fromtimestamp(self._wall_clock(), UTC).strftime("%Y-%m-%d")
        key = BACKOFF_KEY.format(day=day)
        held = self.store.meta_get(key, 0)
        seen = held if isinstance(held, int) and not isinstance(held, bool) and held > 0 else 0
        count = seen + 1
        self.store.meta_set(key, count)
        hold = FIRST_HOLD_S if count == 1 else REPEAT_HOLD_S
        self.net.hold(INDEX_HOST, hold)
        self.net.hold(DATA_HOST, hold)
        raise RateLimited(
            f"Common Crawl answered HTTP {code}; holding for {hold:.0f} s",
            retry_after=hold,
            host="commoncrawl.org",
        )


def _read_record(body: bytes, row: CcRow) -> CcRecord:
    """The first record of ``body`` as a ``CcRecord``; ``NetError`` when there is none to read."""
    unreadable = NetError("the Common Crawl record could not be read", url=DATA_URL)
    try:
        for record in ArchiveIterator(io.BytesIO(body), arc2warc=True):
            http = record.http_headers
            if http is None:
                raise unreadable
            target = record.rec_headers.get_header("WARC-Target-URI")
            stamp = to_ts14(record.rec_headers.get_header("WARC-Date"))
            if not isinstance(target, str) or not target.strip() or stamp is None:
                raise unreadable
            status = int(http.get_statuscode())
            headers = [(str(name), str(value)) for name, value in http.headers]
            payload = record.content_stream().read()
            return CcRecord(
                url=target.strip(),
                timestamp=stamp,
                status=status,
                headers=headers,
                body=bytes(payload),
                filename=row.filename,
                offset=row.offset,
                length=row.length,
            )
    except NetError:
        raise
    except Exception as exc:  # warcio and gzip raise many kinds for broken bytes
        raise unreadable from exc
    raise unreadable
