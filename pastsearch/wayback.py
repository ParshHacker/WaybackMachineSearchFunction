"""The Wayback Machine client: CDX listings, the nearest capture, raw replays and page histories.

Contract section 7 (BUILD2_NOTES decision 1: one HTTP stack). Every request
goes to a documented endpoint of the Internet Archive through ``Net.get``, so
the per-answer cap, the daily limits, the holds, the buckets and the offline
detector apply to each one (each redirect hop included):

* the CDX API (``CDX_URL``, kind ``cdx``) for listings and page histories;
* the availability API (``AVAILABILITY_URL``, kind ``cdx``: it is in the shared
  24-a-minute pool) for the capture nearest a time, as BRIEF_CORRECTIONS asks
  (``sort=closest`` is not documented for the Archive's server);
* the raw ``id_`` replay (``raw_url``, kind ``wayback_page``) for the bytes of
  one capture.

No ``/__wb/`` endpoint, no HTML scraping, no ``sort=closest`` and no resume
key: one call of a method sends at most one request (the redirect hops of a
replay aside), and nothing is ever retried.

The exclusion ledger is consulted everywhere a row could come out: CDX rows and
availability answers, fresh or cached, are filtered through it; a replay is
refused before any request when the address and time asked for are excluded,
and again when a redirect ends on an excluded address or capture. A CDX 403 for
one address (or a replay 403 for the address it refused), and a complete CDX
answer that no longer lists a capture the store held, are reported to
``ExclusionLedger.observe_cdx``. A replay whose redirects leave the Archive is
refused: what came back is not a capture.

This module never opens a per-answer budget (its callers, the tool functions,
do: ``net.ensure_budget``), never stores a page (``fetch`` does), never fetches
bytes the store already holds, and never puts a URL into the message of an
exception it raises itself.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

from pastsearch.config import Config
from pastsearch.lanes import Window
from pastsearch.net import Excluded, Net, NetError, NotArchived, archive_kind
from pastsearch.store import ExternalRootMissing, Store, StoredRecordUnreadable
from pastsearch.surt import urlkey_guess
from pastsearch.util import DateLike, host_of, parse_date, sha1_b32, to_iso, to_ts14
from pastsearch.util import unwrap_archive_url as _unwrap

if TYPE_CHECKING:
    from pastsearch.ledger import ExclusionLedger

__all__ = [
    "AVAILABILITY_URL",
    "CDX_FIELDS",
    "CDX_URL",
    "COLLAPSE_VALUES",
    "MATCH_TYPES",
    "MAX_CDX_LIMIT",
    "MAX_HOST_PAGES",
    "REPLAY_BASE",
    "CdxRow",
    "Memento",
    "Version",
    "Wayback",
    "raw_url",
    "replay_url",
]

CDX_URL = "https://web.archive.org/cdx/search/cdx"
AVAILABILITY_URL = "https://archive.org/wayback/available"
REPLAY_BASE = "https://web.archive.org/web/"
CDX_FIELDS: tuple[str, ...] = (
    "urlkey",
    "timestamp",
    "original",
    "mimetype",
    "statuscode",
    "digest",
    "length",
)
MATCH_TYPES: tuple[str, ...] = ("exact", "prefix", "host", "domain")
COLLAPSE_VALUES: tuple[str, ...] = ("digest", "urlkey")  # and "timestamp:N", N in 4..14
MAX_CDX_LIMIT = 10000
MAX_HOST_PAGES = 500

# Fields a CDX header must name for its rows to be read at all.
_REQUIRED_FIELDS = ("urlkey", "timestamp", "original")
_TS14_RE = re.compile(r"^[0-9]{14}$")
_STATUS_RE = re.compile(r"^[0-9]{3}$")
_COLLAPSE_TIMESTAMP_RE = re.compile(r"^timestamp:([0-9]{1,2})$")
_SERVED_RE = re.compile(r"/web/([0-9]{14})id_/")
# ASCII control characters: never part of an address we send.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# What a bare host name may not hold: a scheme, a port, a path, a query, user info, white space.
_NOT_IN_HOST_RE = re.compile(r"[\s/\\?#@:]")
_MAX_MIME_CHARS = 100

_CDX_UNREADABLE = "the CDX API answer could not be read"
_AVAILABILITY_UNREADABLE = "the availability API answer could not be read"
_REPLAY_LEFT_ARCHIVE = "a Wayback replay was redirected away from the Archive"


# ------------------------------------------------------------------ checks


def _check_url(url: object, what: str = "url") -> str:
    """``url`` itself when it is an http(s) address with a host; ``ValueError`` otherwise.

    The message never repeats the address. White space at either end and
    control characters anywhere are refused too: they cannot be sent as they
    are, and a cache key or ledger key must be the address as given.
    """
    if not isinstance(url, str):
        raise ValueError(f"{what} must be text, got {type(url).__name__}")
    if not url or url != url.strip() or _CONTROL_RE.search(url):
        raise ValueError(
            f"{what} must be an http(s) address with no white space at its ends "
            "and no control characters"
        )
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        parts.port  # noqa: B018 -- a port that is not a number raises ValueError here
    except ValueError:
        raise ValueError(f"{what} is not a readable http(s) address") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{what} must be an http or https address")
    if not hostname or not host_of(url):
        raise ValueError(f"{what} must name a host")
    return url


def _ts14(value: DateLike, what: str = "timestamp") -> str:
    """A 14-digit Wayback timestamp for ``value``; ``ValueError`` when it is not a readable date.

    Fourteen digits that read as a date are kept exactly as given (a CDX
    timestamp is a join key, and the Archive's own year-2000 oddities must
    survive); any other DateLike becomes the 14 digits of the start of the
    period it names (``2005`` is ``20050101000000``).
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{what} must be a date or a Wayback timestamp")
    if isinstance(value, str):
        text = value.strip()
        if _TS14_RE.match(text) and parse_date(text) is not None:
            return text
    ts = to_ts14(value)
    if ts is None:
        raise ValueError(f"{what} is not a readable date")
    return ts


def _check_worker(worker: object) -> bool:
    if not isinstance(worker, bool):
        raise ValueError("worker must be True or False")
    return worker


def _check_limit(limit: object, high: int, what: str = "limit") -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= high:
        raise ValueError(f"{what} must be a whole number from 1 to {high}")
    return limit


def _check_match_type(match_type: object) -> str:
    if not isinstance(match_type, str) or match_type not in MATCH_TYPES:
        raise ValueError(f"match_type must be one of {', '.join(MATCH_TYPES)}")
    return match_type


def _check_status(status: object) -> str | None:
    if status is None:
        return None
    if not isinstance(status, str) or not _STATUS_RE.match(status):
        raise ValueError("status must be None or an HTTP status of 3 digits, such as '200'")
    return status


def _check_mime(mime: object) -> str | None:
    if mime is None:
        return None
    if (
        not isinstance(mime, str)
        or not mime
        or len(mime) > _MAX_MIME_CHARS
        or any(char.isspace() for char in mime)
        or _CONTROL_RE.search(mime)
    ):
        raise ValueError(
            f"mime must be None or a media type of at most {_MAX_MIME_CHARS} characters "
            "with no white space"
        )
    return mime


def _check_collapse(collapse: object) -> str | None:
    if collapse is None:
        return None
    if isinstance(collapse, str):
        if collapse in COLLAPSE_VALUES:
            return collapse
        match = _COLLAPSE_TIMESTAMP_RE.match(collapse)
        if match is not None and 4 <= int(match.group(1)) <= 14:
            return collapse
    raise ValueError("collapse must be None, 'digest', 'urlkey' or 'timestamp:N' with N in 4..14")


def _check_host(host: object) -> str:
    """A bare host name, lower-cased; ``ValueError`` for a scheme, a port, a path or a space."""
    if not isinstance(host, str):
        raise ValueError(f"host must be text, got {type(host).__name__}")
    name = host.lower().rstrip(".")
    if (
        not name
        or _NOT_IN_HOST_RE.search(host)
        or _CONTROL_RE.search(host)
        or not host_of(f"http://{name}/")
    ):
        raise ValueError(
            "host must be a bare host name (no scheme, port, path or white space), "
            "such as www.example.com"
        )
    return name


# ------------------------------------------------------------ data classes


def _optional_text(value: object, what: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{what} must be text or None, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class CdxRow:
    """One line of a CDX answer (or an availability answer made into one), field for field.

    ``urlkey``, ``timestamp`` and ``original`` are kept exactly as the Archive
    sent them (a resolved key is never recomputed). ``timestamp`` is 14 digits.
    ``mimetype``, ``statuscode``, ``digest`` and ``length`` are None where the
    CDX wrote ``-`` or nothing (and ``length`` where it is not a whole number).
    Built directly, a field of the wrong type, a ``timestamp`` that is not 14
    digits naming a real time, or an empty ``original`` raises ``ValueError``.
    """

    urlkey: str
    timestamp: str
    original: str
    mimetype: str | None
    statuscode: str | None
    digest: str | None
    length: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.urlkey, str):
            raise ValueError("CdxRow.urlkey must be text")
        if not isinstance(self.original, str) or not self.original:
            raise ValueError("CdxRow.original must be non-empty text")
        if (
            not isinstance(self.timestamp, str)
            or not _TS14_RE.match(self.timestamp)
            or parse_date(self.timestamp) is None
        ):
            raise ValueError("CdxRow.timestamp must be a 14-digit Wayback timestamp")
        for name in ("mimetype", "statuscode", "digest"):
            _optional_text(getattr(self, name), f"CdxRow.{name}")
        if self.length is not None and (
            isinstance(self.length, bool) or not isinstance(self.length, int)
        ):
            raise ValueError("CdxRow.length must be a whole number or None")

    @property
    def capture_ts(self) -> str:
        """The capture time as ISO-8601 UTC (``YYYY-MM-DDTHH:MM:SSZ``), from ``timestamp``."""
        return to_iso(self.timestamp) or ""  # never "": __post_init__ checked it reads

    def to_dict(self) -> dict[str, Any]:
        """The seven CDX fields plus ``capture_ts``; JSON-ready."""
        data = asdict(self)
        data["capture_ts"] = self.capture_ts
        return data


@dataclass(frozen=True)
class Memento:
    """The bytes of one capture as the Archive replayed them (or as the store held them).

    ``url`` is the address asked for; ``timestamp`` the 14 digits of the
    capture actually served (a redirect may end on another one);
    ``status`` and ``headers`` (pairs, in order) are the replay's HTTP status
    and headers; ``body`` the payload with any transfer or content encoding
    removed; ``replay_url`` and ``raw_url`` the Archive's links to that
    capture of ``url``.
    """

    url: str
    timestamp: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    replay_url: str
    raw_url: str

    def to_dict(self) -> dict[str, Any]:
        """Every field except ``body``, plus ``body_bytes`` (its length); JSON-ready."""
        return {
            "url": self.url,
            "timestamp": self.timestamp,
            "status": self.status,
            "headers": [[name, value] for name, value in self.headers],
            "replay_url": self.replay_url,
            "raw_url": self.raw_url,
            "body_bytes": len(self.body),
        }


@dataclass(frozen=True)
class Version:
    """One distinct payload of an address over time (rows of one digest merged).

    ``first_ts`` and ``last_ts`` are the 14-digit timestamps of its earliest
    and latest capture, ``captures`` how many captures carried it;
    ``statuscode`` and ``length`` come from the earliest capture, and
    ``replay_url`` links the earliest one.
    """

    digest: str | None
    first_ts: str
    last_ts: str
    captures: int
    statuscode: str | None
    length: int | None
    replay_url: str

    def to_dict(self) -> dict[str, Any]:
        """Every field; JSON-ready."""
        return asdict(self)


# ------------------------------------------------------------- replay links


def replay_url(url: str, ts: DateLike) -> str:
    """``https://web.archive.org/web/<ts14>/<url>``: the Archive's replay of that capture.

    Pure: it sends nothing. ``ValueError`` when ``url`` is not an http(s)
    address with a host or ``ts`` is not a readable date.
    """
    return f"{REPLAY_BASE}{_ts14(ts, 'ts')}/{_check_url(url)}"


def raw_url(url: str, ts: DateLike) -> str:
    """``https://web.archive.org/web/<ts14>id_/<url>``: the raw bytes of that capture.

    Pure: it sends nothing. ``ValueError`` when ``url`` is not an http(s)
    address with a host or ``ts`` is not a readable date.
    """
    return f"{REPLAY_BASE}{_ts14(ts, 'ts')}id_/{_check_url(url)}"


# ------------------------------------------------------------ CDX parsing


def _cell(value: object) -> str | None:
    """A CDX cell as text (``-`` for nothing), or None when it cannot be one."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    return None


def _none_if_blank(value: str) -> str | None:
    return None if value in ("", "-") else value


def _length(value: str) -> int | None:
    text = value.strip()
    if not text.isdigit():
        return None
    return int(text)


def _row_from_cells(cells: Sequence[str]) -> CdxRow | None:
    """A ``CdxRow`` from seven cells in ``CDX_FIELDS`` order; None when the line is unusable."""
    urlkey, timestamp, original, mimetype, statuscode, digest, length = cells
    try:
        return CdxRow(
            urlkey=urlkey,
            timestamp=timestamp.strip(),
            original=original.strip(),
            mimetype=_none_if_blank(mimetype),
            statuscode=_none_if_blank(statuscode),
            digest=_none_if_blank(digest),
            length=_length(length),
        )
    except ValueError:
        return None


def _complete_lines(data: object) -> list[list[str]]:
    """The data lines of a CDX JSON answer, each as seven cells in ``CDX_FIELDS`` order.

    ``data`` is the decoded answer: a list whose first element is the header.
    Fields are mapped by header name, so the column order may vary; a header
    without ``urlkey``, ``timestamp`` or ``original`` is unreadable. A line
    with fewer fields than the header (the resume-key marker and the key
    itself among them) is dropped; a field the header does not name is ``-``.
    ``NetError`` for an answer of any other shape.
    """
    if data is None or data == []:
        return []
    if not isinstance(data, list) or not isinstance(data[0], list):
        raise NetError(_CDX_UNREADABLE, url=CDX_URL)
    header = data[0]
    if not all(isinstance(name, str) for name in header):
        raise NetError(_CDX_UNREADABLE, url=CDX_URL)
    if any(name not in header for name in _REQUIRED_FIELDS):
        raise NetError(_CDX_UNREADABLE, url=CDX_URL)
    where = {name: header.index(name) for name in CDX_FIELDS if name in header}
    lines: list[list[str]] = []
    for line in data[1:]:
        if not isinstance(line, list) or len(line) < len(header):
            continue
        cells = [_cell(line[where[name]]) if name in where else "-" for name in CDX_FIELDS]
        if any(cell is None for cell in cells):
            continue  # a cell of a type no CDX line has: skip the line, keep the answer
        lines.append([cell for cell in cells if cell is not None])
    return lines


def _rows(lines: Sequence[Sequence[str]]) -> list[CdxRow]:
    rows: list[CdxRow] = []
    for line in lines:
        row = _row_from_cells(line)
        if row is not None:
            rows.append(row)
    return rows


def _cached_lines(value: object) -> list[list[str]] | None:
    """The lines of a cached CDX answer, or None when the cache entry is not one (a miss)."""
    if not isinstance(value, dict):
        return None
    lines = value.get("rows")
    if not isinstance(lines, list):
        return None
    for line in lines:
        if (
            not isinstance(line, list)
            or len(line) != len(CDX_FIELDS)
            or not all(isinstance(cell, str) for cell in line)
        ):
            return None
    return lines


def _decode_json(body: bytes, unreadable: str, url: str) -> object:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError included
        raise NetError(unreadable, url=url) from None


# ------------------------------------------------------- availability parsing


def _closest_from_answer(data: object) -> dict[str, Any] | None:
    """``{"timestamp", "status"}`` of an available closest capture, None when there is none.

    ``NetError`` for an answer that is not the availability API's shape, or
    whose available capture has no 14-digit timestamp.
    """
    if not isinstance(data, dict):
        raise NetError(_AVAILABILITY_UNREADABLE, url=AVAILABILITY_URL)
    snapshots = data.get("archived_snapshots")
    if not isinstance(snapshots, dict):
        raise NetError(_AVAILABILITY_UNREADABLE, url=AVAILABILITY_URL)
    closest = snapshots.get("closest")
    if closest is None:
        return None
    if not isinstance(closest, dict):
        raise NetError(_AVAILABILITY_UNREADABLE, url=AVAILABILITY_URL)
    if closest.get("available") is not True:
        return None
    timestamp = _cell(closest.get("timestamp"))
    if timestamp is None or not _TS14_RE.match(timestamp) or parse_date(timestamp) is None:
        raise NetError(_AVAILABILITY_UNREADABLE, url=AVAILABILITY_URL)
    status = _cell(closest.get("status"))
    return {"timestamp": timestamp, "status": None if status is None else _none_if_blank(status)}


def _cached_closest(value: object) -> tuple[bool, dict[str, Any] | None]:
    """``(usable, closest)`` of a cached availability answer; ``(False, None)`` is a miss."""
    if not isinstance(value, dict) or "closest" not in value:
        return False, None
    closest = value["closest"]
    if closest is None:
        return True, None
    if (
        not isinstance(closest, dict)
        or not isinstance(closest.get("timestamp"), str)
        or not _TS14_RE.match(closest["timestamp"])
        or parse_date(closest["timestamp"]) is None
        or not (closest.get("status") is None or isinstance(closest.get("status"), str))
    ):
        return False, None
    return True, closest


# ------------------------------------------------------------------ client


class Wayback:
    """The Wayback Machine client of one install (``app.wayback``; contract section 7.2).

    ``net`` is the install's one ``Net`` (never a second one), ``store`` its
    store (caches, daily row count, held captures and bodies), ``cfg`` its
    configuration (the cache lifetimes) and ``exclusions`` its exclusion
    ledger; with None no row is filtered and nothing is observed (unit tests
    of other rules only).

    Rules every method keeps:

    * a ``url`` that is not an http(s) address with a host raises
      ``ValueError`` before anything else, and so does any other bad argument;
    * every request is one ``net.get`` with the right kind and the caller's
      ``worker`` flag, so ``CapExceeded``, ``BudgetExhausted``,
      ``RateLimited``, ``Offline``, ``NetError``, ``ArchiveBusy`` and the
      ``RuntimeError`` of a Wayback request outside any budget pass through
      unchanged;
    * no method opens a budget, retries, stores a page, or calls an
      undocumented endpoint (no ``/__wb/``, no ``sort=closest``, no HTML).

    One instance may be shared by many threads.
    """

    def __init__(
        self,
        net: Net,
        store: Store,
        cfg: Config,
        exclusions: ExclusionLedger | None = None,
    ) -> None:
        if net is None or store is None or cfg is None:
            raise ValueError("Wayback needs a Net, a Store and a Config")
        self.net = net
        self.store = store
        self.cfg = cfg
        self.exclusions = exclusions

    # ------------------------------------------------------------- helpers

    @staticmethod
    def replay_url(url: str, ts: DateLike) -> str:
        """``https://web.archive.org/web/<ts14>/<url>``; pure. ``ValueError`` for a bad url or ts."""
        return replay_url(url, ts)

    @staticmethod
    def raw_url(url: str, ts: DateLike) -> str:
        """``https://web.archive.org/web/<ts14>id_/<url>``; pure. ``ValueError`` for a bad url or ts."""
        return raw_url(url, ts)

    def _filter(self, rows: list[CdxRow]) -> list[CdxRow]:
        return rows if self.exclusions is None else self.exclusions.filter(rows)

    # ----------------------------------------------------------------- cdx

    def cdx(
        self,
        url: str,
        *,
        match_type: str = "exact",
        date_from: DateLike = None,
        date_to: DateLike = None,
        limit: int = 100,
        status: str | None = "200",
        mime: str | None = None,
        collapse: str | None = "digest",
        worker: bool = False,
    ) -> list[CdxRow]:
        """The CDX rows for ``url``: one request, or none when the answer is cached.

        Sends ``url, output=json, matchType, fl=<CDX_FIELDS>, limit`` and, when
        given, ``from``/``to`` (the window's 14-digit bounds),
        ``filter=statuscode:<status>``, ``filter=mimetype:<mime>`` and
        ``collapse``, in that order. A 200 answer (rows or none) is cached for
        ``cfg.cdx_cache_ttl_days`` under ``"cdx:"`` plus the SHA-1 of the
        query; a cached answer makes no request, spends nothing and observes
        nothing. A fresh 200 counts its rows to the store's daily
        ``cdx_rows``, and, when the answer is complete (an exact query with no
        window, no ``status`` filter, no ``mime``, no ``collapse`` and fewer
        rows than ``limit``), is reported to ``observe_cdx`` with the captures
        the store held, so a capture that vanished is recorded. A query
        filtered to status 200 is never complete: a page the Archive holds
        only as redirects lists no 200 row, yet its capture is not gone.
        Every result, cached or fresh, goes through the exclusion ledger.

        Raises ``ValueError`` for a bad url, ``match_type`` (not one of
        ``MATCH_TYPES``), ``limit`` (not 1..10000), ``status`` (not None or 3
        digits), ``mime``, ``collapse`` (not None, ``digest``, ``urlkey`` or
        ``timestamp:N`` with N in 4..14) or window, before any request;
        ``Excluded`` for a 403 to an exact query (recorded as ``observed_403``
        first); ``NetError`` for a 403 to any other query (nothing recorded: a
        refused listing does not show that every page under it is excluded),
        for any other status but 200, and for an answer that is not CDX JSON;
        and whatever ``Net`` raises.
        """
        _check_url(url)
        _check_match_type(match_type)
        _check_limit(limit, MAX_CDX_LIMIT)
        _check_status(status)
        _check_mime(mime)
        _check_collapse(collapse)
        _check_worker(worker)
        window = Window.of(date_from, date_to)
        from14, to14 = window.ts14()
        params: list[tuple[str, str]] = [
            ("url", url),
            ("output", "json"),
            ("matchType", match_type),
            ("fl", ",".join(CDX_FIELDS)),
            ("limit", str(limit)),
        ]
        if from14 is not None:
            params.append(("from", from14))
        if to14 is not None:
            params.append(("to", to14))
        if status is not None:
            params.append(("filter", f"statuscode:{status}"))
        if mime is not None:
            params.append(("filter", f"mimetype:{mime}"))
        if collapse is not None:
            params.append(("collapse", collapse))
        # The query is encoded once, so the cache key is the query that goes on the wire.
        query = urlencode(params)
        key = "cdx:" + sha1_b32(query.encode("utf-8"))

        cached = _cached_lines(self.store.cache_get(key, self.cfg.cdx_cache_ttl_days))
        if cached is not None:
            return self._filter(_rows(cached))

        response = self.net.get(f"{CDX_URL}?{query}", kind="cdx", worker=worker)
        code = response.status_code
        if code == 403:
            if match_type == "exact":
                if self.exclusions is not None:
                    self.exclusions.observe_cdx(url, 403, None)
                raise Excluded()
            raise NetError("the CDX API refused that listing", url=CDX_URL)
        if code != 200:
            raise NetError(f"the CDX API answered HTTP {code}", url=CDX_URL)
        body = response.content
        data = None if not body.strip() else _decode_json(body, _CDX_UNREADABLE, CDX_URL)
        lines = _complete_lines(data)
        self.store.cache_put(key, {"rows": lines})
        self.store.budget_spend(cdx_rows=len(lines))
        complete = (
            match_type == "exact"
            and window.is_open
            and status is None
            and mime is None
            and collapse is None
            and len(lines) < limit
        )
        if complete and self.exclusions is not None:
            self.exclusions.observe_cdx(
                url, 200, lines, held=self.store.held_captures(url, "wayback")
            )
        return self._filter(_rows(lines))

    # -------------------------------------------------------- availability

    def availability(
        self, url: str, when: DateLike = None, *, worker: bool = False
    ) -> CdxRow | None:
        """The capture of ``url`` nearest ``when`` (the newest when None), or None when there is none.

        One request to the availability API (kind ``cdx``) with ``url`` and,
        when ``when`` is given (not None or blank), ``timestamp`` (14 digits
        of the start of the period ``when`` names), or none when the answer
        is cached
        (``cfg.availability_cache_ttl_days``, under ``"avail:<url>|<ts14>"``;
        "not found" is cached too). The row's ``urlkey`` is
        ``surt.urlkey_guess(url)``, its ``original`` is ``url`` and its
        ``statuscode`` the one the API reports; ``mimetype``, ``digest`` and
        ``length`` are None. None also when the capture is excluded, checked
        on a cached answer too.

        Raises ``ValueError`` for a bad url or an unreadable ``when``;
        ``NetError`` for a status other than 200 or an answer that is not the
        API's JSON (neither is cached); and whatever ``Net`` raises.
        """
        _check_url(url)
        _check_worker(worker)
        # None or blank means no time, as for every DateLike (contract 3.1).
        blank = when is None or (isinstance(when, str) and not when.strip())
        ts14 = None if blank else _ts14(when, "when")
        key = "avail:" + url + "|" + (ts14 or "")
        usable, closest = _cached_closest(
            self.store.cache_get(key, self.cfg.availability_cache_ttl_days)
        )
        if not usable:
            params: list[tuple[str, str]] = [("url", url)]
            if ts14 is not None:
                params.append(("timestamp", ts14))
            response = self.net.get(
                f"{AVAILABILITY_URL}?{urlencode(params)}", kind="cdx", worker=worker
            )
            if response.status_code != 200:
                raise NetError(
                    f"the availability API answered HTTP {response.status_code}",
                    url=AVAILABILITY_URL,
                )
            closest = _closest_from_answer(
                _decode_json(response.content, _AVAILABILITY_UNREADABLE, AVAILABILITY_URL)
            )
            self.store.cache_put(key, {"closest": closest})
        if closest is None:
            return None
        row = CdxRow(
            urlkey=urlkey_guess(url),
            timestamp=closest["timestamp"],
            original=url,
            mimetype=None,
            statuscode=closest.get("status"),
            digest=None,
            length=None,
        )
        if self.exclusions is not None and self.exclusions.is_excluded(url, row.timestamp):
            return None
        return row

    # ------------------------------------------------------------- memento

    def memento(
        self,
        url: str,
        timestamp: DateLike,
        *,
        digest: str | None = None,
        worker: bool = False,
    ) -> Memento:
        """The raw bytes of the capture of ``url`` at ``timestamp`` (the ``id_`` replay).

        Excluded address and time: ``Excluded`` before any request. When
        ``digest`` names a payload whose bytes the store holds
        (``store.has_digest``), the Memento comes from that stored record and
        nothing is sent; a record that cannot be read falls back to the
        request. Otherwise one GET of ``raw_url(url, timestamp)`` (kind
        ``wayback_page``), redirects followed by ``Net`` (each hop spends from
        the budget). The served timestamp is the one in the final address
        (``/web/<14 digits>id_/``), else the one asked for; the address and
        time actually served are checked against the ledger again.

        Returns a Memento for a 200. Raises ``ValueError`` for a bad url,
        timestamp or digest; ``Excluded`` as above, and for a 403 (recorded as
        ``observed_403`` first, against the address that was refused: after a
        redirect to another address, that one, not ``url``); ``NotArchived``
        for a 404; ``NetError`` for any other status, and for an answer from
        outside the Archive (a redirect that left it: what came back is not a
        capture, so it is never returned as one); and whatever ``Net`` raises.
        Never stores anything.
        """
        _check_url(url)
        ts14 = _ts14(timestamp)
        if digest is not None and (not isinstance(digest, str) or not digest.strip()):
            raise ValueError("digest must be None or non-empty text")
        _check_worker(worker)
        if self.exclusions is not None and self.exclusions.is_excluded(url, ts14):
            raise Excluded()
        if digest is not None:
            held = self._held_memento(url, ts14, digest)
            if held is not None:
                return held
        asked = raw_url(url, ts14)
        response = self.net.get(asked, kind="wayback_page", worker=worker, follow_redirects=True)
        final = str(response.url)
        match = _SERVED_RE.search(final)
        served = match.group(1) if match is not None else ts14
        # The address the last answer was about: the one asked for, unless a
        # redirect (to another capture, or a capture that was itself a
        # redirect) ended on another one.
        answered = _unwrap(final) if response.history else url
        if self.exclusions is not None and self.exclusions.is_excluded(answered, served):
            raise Excluded()
        if archive_kind(final) is None:
            # A redirect left the Archive: whatever came back is not a capture,
            # and calling it one would date a page by a time it was not copied.
            raise NetError(_REPLAY_LEFT_ARCHIVE, url=asked)
        code = response.status_code
        if code == 200:
            return Memento(
                url=url,
                timestamp=served,
                status=200,
                headers=[(name, value) for name, value in response.headers.multi_items()],
                body=response.content,
                replay_url=replay_url(url, served),
                raw_url=raw_url(url, served),
            )
        if code == 404:
            raise NotArchived()
        if code == 403:
            # Recorded against the address that was refused: after a redirect
            # that is not the one asked for, and an observed_403 entry covers
            # everything under its address for all time.
            if self.exclusions is not None:
                self.exclusions.observe_cdx(answered, 403, None)
            raise Excluded()
        raise NetError(f"a Wayback replay answered HTTP {code}", url=asked)

    def _held_memento(self, url: str, ts14: str, digest: str) -> Memento | None:
        """The Memento of the stored record with ``digest``; None when the store cannot give it."""
        if not self.store.has_digest(digest):
            return None
        where = self.store.locate(digest)
        if where is None or where.get("warc_path") is None or where.get("warc_offset") is None:
            return None
        try:
            record = self.store.read_warc_record(where["warc_path"], where["warc_offset"])
        except (ExternalRootMissing, StoredRecordUnreadable, OSError):
            return None
        return Memento(
            url=url,
            timestamp=ts14,
            status=int(record.get("status") or 0),
            headers=[(str(k), str(v)) for k, v in record.get("http_headers") or []],
            body=bytes(record.get("body") or b""),
            replay_url=replay_url(url, ts14),
            raw_url=raw_url(url, ts14),
        )

    # ------------------------------------------------------------- history

    def history(
        self,
        url: str,
        date_from: DateLike = None,
        date_to: DateLike = None,
        limit: int = 200,
    ) -> list[Version]:
        """The distinct versions of ``url`` in the window, oldest first.

        One ``cdx`` call (exact, ``status="200"``, no collapse, ``limit``
        rows), so at most one request. Rows are grouped by digest in code: the
        CDX collapses only neighbouring lines, so A-B-A gives two Versions
        here, not three. A row without a digest is a version of its own. Each
        Version's ``statuscode`` and ``length`` come from its earliest row.
        Excluded rows are left out (by ``cdx``).

        Raises ``ValueError`` for a bad url, window or ``limit`` (not
        1..10000), and whatever ``cdx`` raises.
        """
        _check_url(url)
        _check_limit(limit, MAX_CDX_LIMIT)
        rows = self.cdx(
            url,
            match_type="exact",
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            status="200",
            collapse=None,
        )
        groups: dict[str, list[CdxRow]] = {}
        singles: list[list[CdxRow]] = []
        for row in rows:
            if row.digest is None:
                singles.append([row])
            else:
                groups.setdefault(row.digest, []).append(row)
        versions: list[Version] = []
        for group in [*groups.values(), *singles]:
            ordered = sorted(group, key=_row_order)
            first, last = ordered[0], ordered[-1]
            versions.append(
                Version(
                    digest=first.digest,
                    first_ts=first.timestamp,
                    last_ts=last.timestamp,
                    captures=len(ordered),
                    statuscode=first.statuscode,
                    length=first.length,
                    replay_url=replay_url(url, first.timestamp),
                )
            )
        versions.sort(key=lambda v: (to_ts14(v.first_ts) or v.first_ts, v.digest or ""))
        return versions

    # ------------------------------------------------------- host captures

    def host_captures(
        self,
        host: str,
        date_from: DateLike,
        date_to: DateLike,
        max_pages: int = MAX_HOST_PAGES,
        *,
        worker: bool = False,
    ) -> list[CdxRow]:
        """The HTML pages of ``host`` captured in the window: one CDX request, never a second.

        ``cdx("http://<host>/", match_type="host", ..., limit=max_pages,
        status="200", mime="text/html", collapse="urlkey")``. A full answer
        (``max_pages`` rows) is not followed by another request: a sweep of
        several pages needs the operator's ``archive_permission.json``, which
        is not built. The method does not know the mode; its callers allow it
        in local mode only.

        Raises ``ValueError`` when ``host`` is not a bare host name (it holds
        a scheme, a port, a path or white space), when ``max_pages`` is not
        1..500, or when both bounds are None; and whatever ``cdx`` raises.
        """
        name = _check_host(host)
        _check_limit(max_pages, MAX_HOST_PAGES, "max_pages")
        Window.of(date_from, date_to, require=True)
        return self.cdx(
            f"http://{name}/",
            match_type="host",
            date_from=date_from,
            date_to=date_to,
            limit=max_pages,
            status="200",
            mime="text/html",
            collapse="urlkey",
            worker=worker,
        )


def _row_order(row: CdxRow) -> tuple[str, str]:
    """Rows in time order; the Archive's year-2000 oddities sort by the time they stand for."""
    return (to_ts14(row.timestamp) or row.timestamp, row.timestamp)
