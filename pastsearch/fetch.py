"""The fetch chain: one page, as near as can be to the time asked for (contract 8.1).

``fetch(app, url, when)`` tries, in this order (BUILD2_NOTES, the fetch chain):

``live``
    The page's own site, in local mode only and only when ``when`` is not in
    the past. Shared mode never touches the live web: a shared service that
    fetched any address a caller names would be an open proxy (contract 3.3).
``wayback``
    The capture of the Wayback Machine nearest ``when`` (``app.wayback``:
    the availability API, then the raw ``id_`` replay).
``commoncrawl``
    The capture nearest ``when`` in the one Common Crawl crawl that started
    nearest it (``commoncrawl.CommonCrawl``).
``local``
    The pastsearch store: the newest capture, or the one nearest ``when``.

The first step that yields a page ends the chain. Every remote page is stored
with its bytes, headers and capture time (a live one only when
``cfg.store_live``), and ``Store.record_fetch`` counts every attempt. Two short
cuts keep the client from fetching bytes it holds: an exact 14-digit ``when``
already in the store is returned at once, and a Wayback capture already held
is read from the store.

What every call guarantees:

- a replay link (``https://web.archive.org/web/<ts>/<address>``, Arquivo.pt,
  pywb) is unwrapped first and is never fetched as a live page;
- an excluded address, or an excluded capture met anywhere in the chain,
  raises ``Excluded`` (step 1 makes no request at all);
- every page returned, stored ones included, has passed the exclusion ledger
  at its own capture time and the licence gate of the mode;
- the question goes to ``store.asks`` and nowhere else;
- the per-answer budget is open around all of the work (``ensure_budget``),
  so a nested call shares its caller's cap of 6 Archive requests;
- nothing is retried: a step that fails is noted and the chain goes on.

``live_check`` is the dead-page check search uses in local mode: one live GET,
never stored.

This module must never construct a ``Net``, never pass ``uncapped``, never
retry, never write the question anywhere but ``asks``, and never return full
text in shared mode.
"""

from __future__ import annotations

import math
import re
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pastsearch import commoncrawl, extract, licences
from pastsearch.coverage import Coverage, LaneEntry
from pastsearch.lanes import REASON_DISABLED, Window, gate_context, result_from_exception
from pastsearch.mode import capabilities
from pastsearch.models import Page, date_basis_for
from pastsearch.net import (
    ArchiveBusy,
    BudgetExhausted,
    CapExceeded,
    Excluded,
    NetError,
    NotArchived,
    Offline,
    PastsearchError,
    RateLimited,
    ensure_budget,
)
from pastsearch.util import (
    ARCHIVE_HOSTS,
    DateLike,
    host_of,
    parse_date,
    sha1_b32,
    to_iso,
    to_ts14,
    unwrap_archive_url,
    url_key,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pastsearch.app import App

__all__ = [
    "FETCH_STEPS",
    "HTML_TYPES",
    "MAX_FETCH_CHARS",
    "NOTE_HOST_CAP",
    "NOTE_SHARED_TEXT",
    "REFUSALS",
    "FetchResult",
    "fetch",
    "live_check",
]

FETCH_STEPS: tuple[str, ...] = ("live", "wayback", "commoncrawl", "local")

# The largest max_chars a caller may ask for.
MAX_FETCH_CHARS = 200_000

# The Content-Types a page must have to be read and stored.
HTML_TYPES: tuple[str, ...] = ("text/html", "application/xhtml+xml")

# The refusals of step 8: when no step yields a page, the first of these is raised again.
REFUSALS: tuple[type[PastsearchError], ...] = (
    Offline,
    RateLimited,
    BudgetExhausted,
    CapExceeded,
    ArchiveBusy,
)

# Fixed notes and coverage reasons (never an exception's text, which can hold URLs).
NOTE_HOST_CAP = "per-host daily limit reached"
NOTE_SHARED_TEXT = "full text is shown in local mode only"
_LICENCE_TEXT = "not served in this mode (licence)"
_REASON_SHARED = "local mode only"
_REASON_ARCHIVE = "an archive address is not a live page"
_REASON_PAST = "the date asked for is in the past"
_TOO_LARGE = "page too large"

# The timestamp of a replay path, as util.unwrap_archive_url reads the path:
# /web/<ts><flags>/<url>, /wayback/<ts>/<url>, /noFrame/replay/<ts>/<url>, /<coll>/<ts>/<url>.
_REPLAY_TS_RE = re.compile(
    r"^/(?:noFrame/replay|[^/?#]+)/(?P<ts>[0-9]{4,14})[a-z_]*/+https?:/+", re.IGNORECASE
)


# --------------------------------------------------------------------- result


@dataclass
class FetchResult:
    """One page from the fetch chain.

    ``page`` is the capture returned; ``text`` its clean text (``""`` in
    shared mode, else at most ``max_chars`` characters, ``truncated`` saying
    whether it was cut); ``fetched_via`` the step that gave it (one of
    ``FETCH_STEPS``: ``local`` also for a capture the store already held);
    ``label`` its period label against ``when`` (``"U"`` without one);
    ``notes`` short code-written lines about the steps that did not give the
    page; ``page_id`` the store row (None only for a live page that was not
    stored). ``ValueError`` for a ``fetched_via`` outside ``FETCH_STEPS``.
    """

    page: Page
    text: str
    fetched_via: str
    truncated: bool
    label: str
    notes: list[str]
    page_id: int | None = None

    def __post_init__(self) -> None:
        if self.fetched_via not in FETCH_STEPS:
            raise ValueError(f"fetched_via must be one of {FETCH_STEPS}, got {self.fetched_via!r}")
        self.notes = list(self.notes)

    def to_dict(self) -> dict[str, Any]:
        """``{"page", "text", "fetched_via", "truncated", "label", "notes", "page_id"}``, JSON-ready."""
        return {
            "page": self.page.to_dict(),
            "text": self.text,
            "fetched_via": self.fetched_via,
            "truncated": self.truncated,
            "label": self.label,
            "notes": list(self.notes),
            "page_id": self.page_id,
        }


# -------------------------------------------------------------------- helpers


def _check_url(url: object) -> str:
    """``url`` stripped when it is an http(s) address with a host; else ``ValueError``.

    The message never repeats the address.
    """
    if not isinstance(url, str):
        raise ValueError(f"url must be text, got {type(url).__name__}")
    text = url.strip()
    try:
        scheme = urlsplit(text).scheme.lower()
    except ValueError:
        raise ValueError("url is not a readable address") from None
    if scheme not in ("http", "https") or not host_of(text):
        raise ValueError("url must be an http(s) address with a host")
    return text


def _on_archive_host(url_or_host: str) -> bool:
    """True when the host is one of ``util.ARCHIVE_HOSTS`` or a subdomain of one."""
    host = host_of(url_or_host)
    return bool(host) and any(host == name or host.endswith("." + name) for name in ARCHIVE_HOSTS)


def _replay_timestamp(link: str) -> str | None:
    """The digits of the outermost replay path of ``link`` (``/web/<ts>/...``), or None."""
    try:
        netloc = urlsplit(link).netloc
    except ValueError:
        return None
    if not netloc:
        return None
    match = _REPLAY_TS_RE.match(link.split(netloc, 1)[1])
    return match["ts"] if match else None


def _content_type(headers: Sequence[tuple[str, str]]) -> str | None:
    """The first ``Content-Type`` of a list of header pairs, or None."""
    for name, value in headers:
        if name.lower() == "content-type":
            return value
    return None


def _is_html(content_type: str | None) -> bool:
    """True for ``text/html`` and ``application/xhtml+xml``, whatever the parameters."""
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower() in HTML_TYPES


def _exact_ts14(when: DateLike) -> str | None:
    """The 14-digit timestamp when ``when`` names one second (14 digits, a time of day); else None."""
    start = parse_date(when)
    end = parse_date(when, end=True)
    if start is None or end is None:
        return None
    if start.replace(microsecond=0) != end.replace(microsecond=0):
        return None  # a year, a month, a day: a period, not an instant
    return to_ts14(start)


def _same_page(a: str, b: str) -> bool:
    """True when two addresses name one page (``util.url_key``: scheme, ``www.``, case aside)."""
    key = url_key(a)
    return bool(key) and key == url_key(b)


def _best_cc_row(
    rows: Sequence[commoncrawl.CcRow], url: str, when: DateLike
) -> commoncrawl.CcRow | None:
    """The row of ``url`` with status 200, an HTML type and the timestamp nearest ``when``.

    The newest such row when ``when`` is None; ties go to the earlier
    capture. A row for another address (by ``util.url_key``) is never
    chosen: its record would be stored as a capture of ``url``. None when no
    row qualifies.
    """
    dated: list[tuple[datetime, commoncrawl.CcRow]] = []
    for row in rows:
        captured = parse_date(row.timestamp)
        if (
            row.status == "200"
            and _is_html(row.mime)
            and captured is not None
            and _same_page(row.url, url)
        ):
            dated.append((captured, row))
    if not dated:
        return None
    target = parse_date(when) if when is not None else None
    if target is None:
        return max(dated, key=lambda pair: pair[0])[1]
    return min(dated, key=lambda pair: (abs((pair[0] - target).total_seconds()), pair[0]))[1]


@dataclass
class _Found:
    """A page a step yielded: the page, the step it is reported as, its row, its unstored text."""

    page: Page
    via: str
    page_id: int | None
    text: str | None = None


# ---------------------------------------------------------------------- chain


@dataclass
class _Chain:
    """The state of one ``fetch`` call while it walks the steps."""

    app: App
    url: str
    when: DateLike
    mode: str
    worker: bool
    ask_id: int | None
    coverage: Coverage | None
    archive_address: bool
    notes: list[str] = field(default_factory=list)
    first_refusal: PastsearchError | None = None
    remote_ok: bool = True
    _started: float = 0.0

    # -- bookkeeping

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def _lane(self, step: str) -> LaneEntry | None:
        return None if self.coverage is None else self.coverage.lane(step)

    def _ms(self) -> float:
        return max(0.0, (self.app.clock() - self._started) * 1000.0)

    def begin(self) -> None:
        self._started = self.app.clock()

    def searched(self, step: str, hits: int) -> None:
        lane = self._lane(step)
        if lane is not None:
            lane.searched(hits, ms=self._ms())

    def skipped(self, step: str, status: str, reason: str) -> None:
        lane = self._lane(step)
        if lane is not None:
            lane.skipped(status, reason)

    def failed(self, step: str, exc: PastsearchError) -> None:
        """Note a step that raised; ``Excluded`` stops the chain, everything else lets it go on."""
        if isinstance(exc, Excluded):
            raise exc
        lane = self._lane(step)
        if isinstance(exc, NotArchived):
            self.note(f"{step}: no capture")
            if lane is not None:
                lane.searched(0, ms=self._ms())
            return
        if isinstance(exc, NetError) and exc.too_large:
            self.note(f"{step}: {_TOO_LARGE}")
            if lane is not None:
                lane.skipped("error", _TOO_LARGE, ms=self._ms())
            return
        result = result_from_exception(exc)
        self.note(f"{step}: {result.reason}")
        if lane is not None:
            lane.skipped(
                result.status, result.reason, ms=self._ms(), retry_after_s=result.retry_after_s
            )
        if isinstance(exc, REFUSALS) and self.first_refusal is None:
            self.first_refusal = exc

    def allowed(self, step: str) -> bool:
        """Whether a remote step may run: its source's licence in this mode, and the host cap."""
        ok, _ = licences.lane_allowed(step, self.mode, self.app.sources)
        if not ok:
            self.note(f"{step}: {_LICENCE_TEXT}")
            self.skipped(step, "not_enabled", _LICENCE_TEXT)
            return False
        if not self.remote_ok:
            self.skipped(step, "skipped_budget", NOTE_HOST_CAP)
            return False
        return True

    def check_excluded(self, url: str, capture_ts: object) -> None:
        if self.app.exclusions.is_excluded(url, capture_ts):  # type: ignore[arg-type]
            raise Excluded()

    # -- the walk

    def run(self) -> _Found:
        """Steps 4 to 8: the short cut, the host cap, the chain; the page, or the error to raise."""
        exact = _exact_ts14(self.when) if self.when is not None else None
        if exact is not None:
            self.begin()
            held = self.app.store.find_capture_id(self.url, self.when)
            if held is not None and to_ts14(held[1].capture_ts) == exact:
                found = self.accept(_Found(held[1], "local", held[0]), "local")
                if found is not None:
                    return found
        if self.app.store.host_fetches_today(self.url) >= self.app.cfg.per_host_daily_cap:
            self.remote_ok = False
            self.note(NOTE_HOST_CAP)
        steps = {
            "live": self.try_live,
            "wayback": self.try_wayback,
            "commoncrawl": self.try_commoncrawl,
            "local": self.try_local,
        }
        for step in FETCH_STEPS:
            self.begin()
            yielded = steps[step]()
            if yielded is None:
                continue
            found = self.accept(yielded, step)
            if found is not None:
                return found
        if self.first_refusal is not None:
            raise self.first_refusal
        raise NotArchived()

    def accept(self, found: _Found, step: str) -> _Found | None:
        """Step 9's last checks on a page a step yielded: the ledger, then the licence gate."""
        self.check_excluded(found.page.url, found.page.capture_ts)
        if not licences.gate([found.page], gate_context(self.mode), self.app.sources):
            self.note(f"{step}: {_LICENCE_TEXT}")
            self.searched(step, 0)
            return None
        self.searched(step, 1)
        return found

    # -- the steps (each returns what it yielded, or None after noting why not)

    def try_live(self) -> _Found | None:
        step = "live"
        if self.mode != "local":
            self.skipped(step, "not_enabled", _REASON_SHARED)
            return None
        if self.archive_address:
            self.skipped(step, "not_enabled", _REASON_ARCHIVE)
            return None
        if self.when is not None and self._in_past():
            self.skipped(step, "not_enabled", _REASON_PAST)
            return None
        if not self.allowed(step):
            return None
        self.app.store.record_fetch(host_of(self.url))
        try:
            response = self.app.net.get(self.url, kind="live")
        except PastsearchError as exc:
            self.failed(step, exc)
            return None
        if _on_archive_host(str(response.url)):
            # A dead site that redirects to its archived copy: that is not a live page.
            self.note(f"{step}: redirected into an archive")
            self.searched(step, 0)
            return None
        if response.status_code != 200:
            self.note(f"{step}: HTTP {response.status_code}")
            self.searched(step, 0)
            return None
        content_type = response.headers.get("content-type")
        if not _is_html(content_type):
            self.note(f"{step}: not HTML")
            self.searched(step, 0)
            return None
        now = to_iso(datetime.fromtimestamp(self.app.wall_clock(), UTC))
        return self.store_remote(
            step,
            body=response.content,
            content_type=content_type,
            status=response.status_code,
            headers=list(response.headers.multi_items()),
            capture_ts=now,
            replay_url=None,
            keep=self.app.cfg.store_live,
        )

    def try_wayback(self) -> _Found | None:
        step = "wayback"
        if not self.allowed(step):
            return None
        try:
            row = self.app.wayback.availability(self.url, self.when, worker=self.worker)  # type: ignore[attr-defined]
        except PastsearchError as exc:
            self.failed(step, exc)
            return None
        if row is None:
            self.note(f"{step}: no capture")
            self.searched(step, 0)
            return None
        capture = to_iso(row.timestamp)
        self.check_excluded(self.url, capture)
        held = self.app.store.find_capture_id(self.url, capture)
        if held is not None and capture is not None and to_iso(held[1].capture_ts) == capture:
            return _Found(held[1], "local", held[0])
        self.app.store.record_fetch(host_of(self.url))
        try:
            memento = self.app.wayback.memento(self.url, row.timestamp, worker=self.worker)  # type: ignore[attr-defined]
        except PastsearchError as exc:
            self.failed(step, exc)
            return None
        if memento.status != 200:
            self.note(f"{step}: HTTP {memento.status}")
            self.searched(step, 0)
            return None
        headers = [(str(name), str(value)) for name, value in memento.headers]
        content_type = _content_type(headers)
        if not _is_html(content_type):
            self.note(f"{step}: not HTML")
            self.searched(step, 0)
            return None
        return self.store_remote(
            step,
            body=memento.body,
            content_type=content_type,
            status=memento.status,
            headers=headers,
            capture_ts=to_iso(memento.timestamp),
            replay_url=memento.replay_url,
        )

    def try_commoncrawl(self) -> _Found | None:
        step = "commoncrawl"
        if not self.app.cfg.enable_commoncrawl:
            self.skipped(step, "not_enabled", REASON_DISABLED)
            return None
        if not self.allowed(step):
            return None
        self._terms_note(step)
        client = commoncrawl.CommonCrawl(
            self.app.net, self.app.store, self.app.cfg, wall_clock=self.app.wall_clock
        )
        try:
            rows = client.lookup(self.url, self.when)
        except PastsearchError as exc:
            self.failed(step, exc)
            return None
        row = _best_cc_row(rows, self.url, self.when)
        if row is None:
            self.note(f"{step}: no capture")
            self.searched(step, 0)
            return None
        self.check_excluded(self.url, row.capture_ts)
        self.app.store.record_fetch(host_of(self.url))
        try:
            record = client.fetch_record(row)
            if not _same_page(record.url, self.url):
                # The bytes at that offset are another page's record: never store them as this one.
                raise NetError("the Common Crawl record is not the page asked for", url=row.url)
        except PastsearchError as exc:
            self.failed(step, exc)
            return None
        if record.status != 200:
            self.note(f"{step}: HTTP {record.status}")
            self.searched(step, 0)
            return None
        content_type = _content_type(record.headers)
        if not _is_html(content_type):
            self.note(f"{step}: not HTML")
            self.searched(step, 0)
            return None
        return self.store_remote(
            step,
            body=record.body,
            content_type=content_type,
            status=record.status,
            headers=list(record.headers),
            capture_ts=to_iso(record.timestamp),
            replay_url=None,
        )

    def try_local(self) -> _Found | None:
        step = "local"
        held = self.app.store.find_capture_id(self.url, self.when)
        if held is None:
            self.note(f"{step}: no capture")
            self.searched(step, 0)
            return None
        return _Found(held[1], "local", held[0])

    # -- helpers of the steps

    def _in_past(self) -> bool:
        """True when ``when`` ends before 00:00 UTC today (by ``app.wall_clock``)."""
        end = parse_date(self.when, end=True)
        today = datetime.fromtimestamp(self.app.wall_clock(), UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return end is not None and end < today

    def _terms_note(self, step: str) -> None:
        """Contract 3.7: say that nobody has read a source's terms yet, once."""
        entry = self.app.sources.get(step)
        if entry is None or entry.get("terms_checked_on") is not None:
            return
        text = f"{entry['name']}: terms of use not yet read by a person"
        self.note(text)
        if self.coverage is not None:
            self.coverage.note("terms", text)

    def store_remote(
        self,
        step: str,
        *,
        body: bytes,
        content_type: str | None,
        status: int,
        headers: list[tuple[str, str]],
        capture_ts: str | None,
        replay_url: str | None,
        keep: bool = True,
    ) -> _Found:
        """Step 7: check the capture against the ledger, read it, and store it (when ``keep``)."""
        self.check_excluded(self.url, capture_ts)
        extracted = extract.extract(extract.decode_html(body, content_type), self.url, capture_ts)
        page = Page(
            url=self.url,
            host=host_of(self.url),
            title=extracted.title,
            source=step,
            capture_ts=capture_ts,
            dateline=extracted.dateline,
            date_basis=date_basis_for(extracted.dateline, capture_ts),
            replay_url=replay_url,
            digest=sha1_b32(body),
        )
        if not keep:
            return _Found(page, step, None, extracted.text)
        page_id, _ = self.app.store.add_page(
            page,
            extracted.text,
            raw=body,
            http_status=status,
            http_headers=headers,
            outlinks=extracted.outlinks,
            blogroll=extracted.blogroll,
            ask_id=self.ask_id,
        )
        return _Found(page, step, page_id)


# ---------------------------------------------------------------------- fetch


def _check_when(when: object) -> DateLike:
    """``when`` as given (blank text: None) when it is a readable DateLike; else ``ValueError``."""
    if when is None or (isinstance(when, str) and not when.strip()):
        return None
    Window.of(when, when)  # type: ignore[arg-type]  # the same reading the label uses
    return when  # type: ignore[return-value]


def fetch(
    app: App,
    url: str,
    when: DateLike = None,
    max_chars: int = 20000,
    *,
    question: str | None = None,
    worker: bool = False,
    mode: str = "shared",
    coverage: Coverage | None = None,
) -> FetchResult:
    """One page of ``url`` as near as can be to ``when``, through the fetch chain (contract 8.1).

    ``when`` is a DateLike (None: no time asked for). ``max_chars`` (1 to
    ``MAX_FETCH_CHARS``) bounds the text returned in local mode. ``question``
    is recorded in ``app.store.asks`` and nowhere else. ``mode`` is
    ``"shared"`` (no live web, no full text) or ``"local"``. ``worker`` is for
    the frontier worker only and is refused unless ``cfg.worker_enabled``:
    it skips the per-answer budget. ``coverage``, when given, gets one lane
    per step that was tried or skipped (``live``, ``wayback``,
    ``commoncrawl``, ``local``) and the terms note.

    A replay link is unwrapped to the address it replays, and its timestamp
    becomes ``when`` when none was given; an address still on an archive host
    is never fetched as a live page.

    Returns a ``FetchResult``. Raises ``ValueError`` for a bad argument (and
    makes no request), ``Excluded`` for an excluded address or capture,
    ``NotArchived`` when no step found a copy, or else the first ``Offline``,
    ``RateLimited``, ``BudgetExhausted``, ``CapExceeded`` or ``ArchiveBusy``
    that stopped a step when no step found a copy. Never retries; never
    sends more Archive requests than the open budget allows.
    """
    url = _check_url(url)
    when = _check_when(when)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError(f"max_chars must be a whole number, got {max_chars!r}")
    if not 1 <= max_chars <= MAX_FETCH_CHARS:
        raise ValueError(f"max_chars must be from 1 to {MAX_FETCH_CHARS}, got {max_chars}")
    gate_context(mode)  # ValueError for a mode that is not "shared" or "local"
    caps = capabilities(mode)
    if question is not None and not isinstance(question, str):
        raise ValueError(f"question must be text or None, got {type(question).__name__}")
    if not isinstance(worker, bool):
        raise ValueError(f"worker must be True or False, got {worker!r}")
    if worker and not app.cfg.worker_enabled:
        raise ValueError("worker=True is for the frontier worker, which is turned off")
    if coverage is not None and not isinstance(coverage, Coverage):
        raise ValueError(f"coverage must be a coverage.Coverage, got {type(coverage).__name__}")

    # A replay link is the page it replays, at the time it names.
    unwrapped = unwrap_archive_url(url)
    if unwrapped != url:
        stamp = _replay_timestamp(url)
        url = _check_url(unwrapped)
        if when is None and stamp is not None:
            if parse_date(stamp) is None:
                raise ValueError("the replay link's timestamp is not a readable date")
            when = stamp

    # 1. Exclusion, before anything else.
    if app.exclusions.is_excluded(url, when):  # type: ignore[arg-type]
        raise Excluded()
    # 2. The question goes to asks, and only there.
    ask_id = app.store.asks.record(question, tool="fetch") if question else None
    # 3. The per-answer budget, shared with any caller's.
    budget: AbstractContextManager[object] = (
        nullcontext() if worker else ensure_budget(app.cfg.per_answer_cap)
    )
    chain = _Chain(
        app=app,
        url=url,
        when=when,
        mode=mode,
        worker=worker,
        ask_id=ask_id,
        coverage=coverage,
        archive_address=_on_archive_host(url),
    )
    with budget:
        found = chain.run()

    page = found.page
    label = Window.of(when, when).label(page.dateline, page.capture_ts) if when is not None else "U"
    if caps.full_text:
        if found.page_id is not None:
            full = app.store.get_text(found.page_id)
        else:
            full = found.text or ""
        text, truncated = full[:max_chars], len(full) > max_chars
    else:
        text, truncated = "", False
        chain.note(NOTE_SHARED_TEXT)
    return FetchResult(
        page=page,
        text=text,
        fetched_via=found.via,
        truncated=truncated,
        label=label,
        notes=chain.notes,
        page_id=found.page_id,
    )


# ----------------------------------------------------------------- live check


def _check_result(url: str, status: int | None, alive: bool | None, reason: str) -> dict[str, Any]:
    return {"url": url, "status": status, "alive": alive, "reason": reason}


def live_check(app: App, url: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """One live GET of ``url`` (kind ``live``, never stored): is the page still there?

    Returns ``{"url": url, "status": int | None, "alive": bool | None, "reason": str}``:

    - ``alive`` True: the final status is 200..399 and
      ``extract.looks_parked`` is False for the page (reason ``""``);
    - ``alive`` False: any other status (reason ``"HTTP <code>"``), a parked
      domain (``"parked domain"``), or an address whose redirects end in an
      archive (``"redirected to an archive"``: the site no longer serves the
      page itself);
    - ``alive`` None, status None: ``Offline`` (``"offline"``), a time-out
      (``"timed out"``) or another ``NetError`` (``"could not connect"``); an
      address on an archive host, which is not requested at all (``"archive
      address"``: an archive is not a live site, and the request would count
      as a Wayback request); any other refusal by Net (``"not checked"``),
      which happens when a live address redirects into the Archive and that
      hop is refused (``CapExceeded``, ``BudgetExhausted``, ``RateLimited``,
      ``ArchiveBusy``).

    The request runs inside ``net.ensure_budget(app.cfg.per_answer_cap)``,
    which reuses the caller's budget when one is open, so a hop into the
    Archive is capped and never raises ``RuntimeError``. A plain live answer
    spends nothing from the budget. Raises only ``ValueError`` (a url that is
    not http(s) with a host, or a ``timeout`` that is not a finite number
    above 0). Does not check the mode; the caller does.
    """
    url = _check_url(url)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(f"timeout must be a finite number of seconds above 0, got {timeout!r}")
    if _on_archive_host(url):
        return _check_result(url, None, None, "archive address")
    try:
        with ensure_budget(app.cfg.per_answer_cap):
            response = app.net.get(url, kind="live", timeout=float(timeout))
    except Offline:
        return _check_result(url, None, None, "offline")
    except NetError as exc:
        return _check_result(url, None, None, "timed out" if exc.timed_out else "could not connect")
    except PastsearchError:
        return _check_result(url, None, None, "not checked")
    status = response.status_code
    if _on_archive_host(str(response.url)):
        return _check_result(url, status, False, "redirected to an archive")
    if not 200 <= status <= 399:
        return _check_result(url, status, False, f"HTTP {status}")
    text = extract.decode_html(response.content, response.headers.get("content-type"))
    if extract.looks_parked(text, url):
        return _check_result(url, status, False, "parked domain")
    return _check_result(url, status, True, "")
