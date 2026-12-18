"""Where the side modules meet the search code.

The side modules (compare, trail files, the topic index, the licence detector,
the opt-out signals) take plain values, so that each can be tested alone. The
search code (the store, the fetch chain, the answers log) holds those values.
Each function here reads from one side and calls the other, and adds no rule of
its own:

``compare_captures``
    ``compare.compare`` with the fetch chain as its ``get_capture``, inside one
    per-answer budget, so comparing two captures can never send more Archive
    requests than one answer may.
``extract_page``
    ``extract.extract`` and ``media_extract.extract_media`` over one parse of
    the page, through the ``on_tree`` hook: the call for the code that stores
    a page and wants its media references too.
``trail_from_records`` and ``records_from_trail``
    A trail file (``trailfile.Trail``) from the next steps ``trails.trails``
    returns, and back.
``hit_from_evidence_row``
    A ``models.Hit`` from one evidence row of the topic index. The row's topic
    label goes to ``extra["topic_label"]`` and never to ``Hit.label``, which is
    a period label.
``detect_record`` and ``detect_stored``
    ``openexport.detect.detect`` over a stored WARC record, with
    ``extract.boilerplate_regions`` telling the parts of the page apart.
``signals_at_capture``
    ``openexport.signals.at_capture`` from the robots.txt and tdmrep.json
    captures the store holds for a host.
``git_commit``
    The commit of the source checkout pastsearch runs from, for an export
    manifest.

Timestamps: the store and ``Hit.to_dict()`` write a capture time as ISO text
(``2005-03-01T00:00:00Z``); CDX rows and trail files use 14 digits. Every side
module reads both, so nothing here converts one into the other unless the
called function asks for one form.

This module must never build a ``Net``, never pass ``uncapped`` or
``worker=True``, and never return a page that did not pass the exclusion
ledger: every page it reads comes through the fetch chain or is checked here.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pastsearch import compare as compare_module
from pastsearch import extract, media_extract, trailfile
from pastsearch.models import Hit, Page, date_basis_for
from pastsearch.openexport import detect as detect_module
from pastsearch.openexport import signals as signals_module
from pastsearch.util import DateLike, parse_date, to_iso, to_ts14

if TYPE_CHECKING:
    from pastsearch.app import App
    from pastsearch.store import Store
    from pastsearch.trails import Trail as TrailRecord

__all__ = [
    "MAX_SIGNAL_GAP_DAYS",
    "ROBOTS_PATH",
    "TDMREP_PATH",
    "capture_reader",
    "compare_captures",
    "detect_record",
    "detect_stored",
    "extract_page",
    "git_commit",
    "hit_from_evidence_row",
    "records_from_trail",
    "signals_at_capture",
    "trail_from_records",
]

ROBOTS_PATH = "/robots.txt"
TDMREP_PATH = "/.well-known/tdmrep.json"

# A held robots.txt or tdmrep.json counts as "from capture time" when it was
# captured within this many days of the page.
MAX_SIGNAL_GAP_DAYS = 366

_GIT_TIMEOUT_S = 5.0


# ------------------------------------------------------------------- compare


def capture_reader(app: App, mode: str) -> Callable[[str, str], Mapping[str, Any] | None]:
    """The ``get_capture(url, ts)`` of ``compare.compare``, reading through the fetch chain.

    Each call is one ``fetch.fetch(app, url, ts, mode=mode)``: the capture
    nearest ``ts``, from the store when it is held, else from the archives,
    counted against the per-answer budget that is open. It returns the
    capture's ``capture_ts``, ``digest``, ``dateline``, ``source``,
    ``replay_url`` and ``title``, with ``text`` (local mode only) and
    ``extractor_version`` (``extract.EXTRACT_VERSION``: every stored text was
    made by it). ``NotArchived`` (no copy anywhere) gives None; every other
    refusal of the fetch chain (``Excluded``, ``CapExceeded``, ``Offline``,
    ...) is raised: ``compare`` turns one that declares an ``error_kind``
    into an error envelope, and ``compare_captures`` does so for the rest.
    """
    from pastsearch import fetch as fetch_module
    from pastsearch.net import NotArchived

    def get_capture(url: str, ts: str) -> Mapping[str, Any] | None:
        try:
            found = fetch_module.fetch(app, url, ts, fetch_module.MAX_FETCH_CHARS, mode=mode)
        except NotArchived:
            return None
        page = found.page
        return {
            "capture_ts": page.capture_ts,
            "digest": page.digest,
            "dateline": page.dateline,
            "source": page.source,
            "replay_url": page.replay_url,
            "title": page.title,
            "text": found.text,
            "extractor_version": extract.EXTRACT_VERSION,
        }

    return get_capture


def compare_captures(
    app: App,
    url: str,
    ts_a: str,
    ts_b: str,
    mode: str,
    *,
    window: tuple[DateLike, DateLike] | None = None,
    max_diff_lines: int = 400,
) -> dict[str, Any]:
    """``compare.compare`` of two captures of ``url``, read through the fetch chain; an envelope.

    Both captures are fetched inside one ``net.ensure_budget(cfg.per_answer_cap)``,
    so the two together send at most one answer's worth of Archive requests
    (a caller's open budget is shared, not replaced). The arguments and the
    envelope are those of ``compare.compare``; ``extractor_version`` is
    ``extract.EXTRACT_VERSION``. A refusal of the fetch chain (the cap is
    used up, the network is down, the Archive asked for a pause, the address
    is excluded) gives its error envelope, never an exception. Bad arguments
    raise ``ValueError`` before anything is fetched.
    """
    from pastsearch import envelope, net

    try:
        with net.ensure_budget(app.cfg.per_answer_cap):
            return compare_module.compare(
                url,
                ts_a,
                ts_b,
                mode,
                get_capture=capture_reader(app, mode),
                window=window,
                extractor_version=extract.EXTRACT_VERSION,
                max_diff_lines=max_diff_lines,
            )
    except net.PastsearchError as exc:
        return envelope.from_exception(exc)


# --------------------------------------------------------------------- media


def extract_page(
    html: bytes | str, url: str, capture_ts: str | None = None
) -> tuple[extract.Extracted, list[media_extract.MediaRef]]:
    """One page read once: what ``extract.extract`` gives, and the page's media references.

    ``media_extract.extract_media`` runs inside ``extract``'s ``on_tree``
    hook, on the tree ``extract`` has just parsed, so the page is parsed one
    time. The arguments are those of ``extract.extract``. A page with no
    document to parse, and a page whose media could not be read, gives an
    empty list; like ``extract`` this does not raise for bad markup.
    """
    found: list[media_extract.MediaRef] = []

    def on_tree(root: Any, page_url: str) -> None:
        found.extend(media_extract.extract_media(root, page_url))

    return extract.extract(html, url, capture_ts, on_tree=on_tree), found


# -------------------------------------------------------------------- trails


def _record_fields(record: object) -> tuple[str, str, str]:
    if isinstance(record, Mapping):
        kind, url, note = record.get("kind"), record.get("url"), record.get("note")
    else:
        kind = getattr(record, "kind", None)
        url = getattr(record, "url", None)
        note = getattr(record, "note", None)
    if not isinstance(kind, str) or not isinstance(url, str) or not isinstance(note, str):
        raise ValueError("a trail record needs a kind, a url and a note, all text")
    return kind, url, note


def trail_from_records(
    name: str,
    records: Iterable[TrailRecord | Mapping[str, Any]],
    *,
    created_at: str | None = None,
) -> trailfile.Trail:
    """A trail file holding the next steps ``trails.trails`` returned, in their order.

    Each record (a ``trails.Trail`` or its ``to_dict()``) becomes one pointer:
    its ``url``, with ``found_by`` its kind (``outlink``, ``blogroll``,
    ``same_voice``, ``co_tagged``) and ``note`` its fixed note. The hit id
    stays behind: it means something only inside the answer that gave it.
    ``ValueError`` for a record without a text kind, url and note, or of a
    kind outside ``trails.TRAIL_KINDS``. The name, the date and the pointers
    are checked when the trail is exported (``trailfile.export_trail``).
    """
    from pastsearch.trails import TRAIL_KINDS

    pointers: list[trailfile.TrailPointer] = []
    for record in records:
        kind, url, note = _record_fields(record)
        if kind not in TRAIL_KINDS:
            raise ValueError(f"a trail record's kind must be one of {TRAIL_KINDS}")
        pointers.append(trailfile.TrailPointer(url=url, found_by=kind, note=note))
    return trailfile.Trail(name=name, pointers=pointers, created_at=created_at)


def records_from_trail(trail: trailfile.Trail) -> list[TrailRecord]:
    """The ``trails.Trail`` records of a trail file's pointers, in order.

    A pointer whose ``found_by`` is one of ``trails.TRAIL_KINDS`` gives one
    record of that kind with the kind's fixed note and no hit id; every other
    pointer (found by hand, or read back from a file, which never carries
    ``found_by``) is left out. ``ValueError`` when ``trail`` is not a
    ``trailfile.Trail``.
    """
    from pastsearch.trails import TRAIL_KINDS, TRAIL_NOTES
    from pastsearch.trails import Trail as Record

    if not isinstance(trail, trailfile.Trail):
        raise ValueError("trail must be a trailfile.Trail")
    return [
        Record(kind=p.found_by, url=p.url, hit_id=None, note=TRAIL_NOTES[p.found_by])
        for p in trail.pointers
        if isinstance(p.found_by, str) and p.found_by in TRAIL_KINDS
    ]


# ------------------------------------------------------------- evidence rows


def hit_from_evidence_row(row: Mapping[str, Any], *, lane: str | None = None) -> Hit:
    """One evidence row of the topic index (Track B contract 4.1) as a ``models.Hit``.

    The page is the row's ``url`` with its ``source_id`` as source, its
    ``title``, its ``description`` as snippet, and its ``capture_ts`` (as ISO
    text) and ``digest`` when the row is resolved. The hit carries the row's
    ``evidence_date``, ``evidence_basis`` and ``count``. ``lane`` defaults to
    the row's ``source_id``.

    The row's topic label goes to ``extra["topic_label"]`` (with
    ``extra["label_kind"]``), never to ``Hit.label``: that field is the period
    label, which ``lanes.finish_hits`` sets. The row's ``source_item`` goes to
    ``extra["source_item"]``, where ``eval.run.score_run`` looks for a
    held-out article. ``ValueError`` for a row that is not a mapping, lacks
    ``url`` or ``source_id``, or holds a value ``Page`` or ``Hit`` refuses.
    """
    if not isinstance(row, Mapping):
        raise ValueError("an evidence row must be a mapping")
    url, source_id = row.get("url"), row.get("source_id")
    if not isinstance(url, str) or not url or not isinstance(source_id, str):
        raise ValueError("an evidence row needs a url and a source_id")
    capture_ts = to_iso(row["capture_ts"]) if row.get("capture_ts") else None
    count = row.get("count")
    page = Page(
        url=url,
        host="",
        title=row.get("title"),
        snippet=row.get("description"),
        source=source_id,
        capture_ts=capture_ts,
        date_basis=date_basis_for(None, capture_ts),
        digest=row.get("digest"),
    )
    return Hit(
        page=page,
        lane=lane if lane is not None else source_id,
        evidence_date=row.get("evidence_date"),
        evidence_basis=row.get("evidence_basis"),
        evidence_count=count if count is not None else 0,
        extra={
            "topic_label": row.get("label"),
            "label_kind": row.get("label_kind"),
            "source_item": row.get("source_item"),
        },
    )


# ---------------------------------------------------------------- openexport


def detect_record(
    warc_record: Mapping[str, Any],
    page: Page,
    rights: detect_module.Rights | None = None,
) -> detect_module.Evidence:
    """The licence evidence of one page, read from its own stored record.

    ``warc_record`` is what ``Store.read_warc_record`` returns (``body`` and
    ``http_headers`` are read); ``page`` gives the address and the exact
    capture time; ``rights`` the reviewed rights files (None: none). The
    parts of the page are told apart by ``extract.boilerplate_regions``.
    ``ValueError`` for a record without a ``body`` of bytes, a page without a
    capture time, and whatever ``detect.detect`` refuses.
    """
    if not isinstance(warc_record, Mapping) or not isinstance(warc_record.get("body"), bytes):
        raise ValueError("warc_record must be a stored record with a body")
    if not isinstance(page, Page) or not page.capture_ts:
        raise ValueError("page must be a Page with a capture time")
    return detect_module.detect(
        warc_record["body"],
        page_url=page.url,
        capture_ts=page.capture_ts,
        headers=list(warc_record.get("http_headers") or ()),
        rights=rights if rights is not None else detect_module.Rights(),
        regions=extract.boilerplate_regions,
    )


def detect_stored(
    app: App, page: Page, rights: detect_module.Rights | None = None
) -> detect_module.Evidence | None:
    """``detect_record`` for a page the store holds; None when its bytes are not held.

    The page is found by its digest (``Store.locate``). A page that is
    excluded at its capture time is refused before anything is read:
    ``net.Excluded``. None for a page without a digest, one the store does
    not hold, and one stored as text only (no WARC record to read).
    """
    from pastsearch.net import Excluded

    if not isinstance(page, Page):
        raise ValueError("page must be a Page")
    if app.exclusions.is_excluded(page.url, page.capture_ts):
        raise Excluded()
    where = app.store.locate(page.digest)
    if where is None or where.get("warc_path") is None:
        return None
    record = app.store.read_warc_record(where["warc_path"], where["warc_offset"])
    return detect_record(record, page, rights)


def _held_near(store: Store, url: str, when: Any, max_gap_days: float) -> dict[str, Any] | None:
    """The stored record of ``url`` captured nearest ``when``, when within the gap; else None."""
    found = store.find_capture_id(url, when)
    if found is None:
        return None
    page = found[1]
    captured = parse_date(page.capture_ts) if page.capture_ts else None
    if captured is None or abs((captured - when).total_seconds()) > max_gap_days * 86400.0:
        return None
    where = store.locate(page.digest)
    if where is None or where.get("warc_path") is None:
        return None
    return store.read_warc_record(where["warc_path"], where["warc_offset"])


def _status_and_text(record: Mapping[str, Any] | None) -> tuple[int | None, str | None]:
    if record is None:
        return None, None
    status = record.get("status")
    body = record.get("body")
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else None
    return (status if isinstance(status, int) and status else None), text


def signals_at_capture(
    host: str,
    ts: DateLike,
    store: Store,
    *,
    page_headers: Mapping[str, str] | Iterable[tuple[str, str]] = (),
    page_html: str | bytes | None = None,
    max_gap_days: float = MAX_SIGNAL_GAP_DAYS,
) -> signals_module.Signals:
    """The opt-out signals of ``host`` as held from the time of one capture.

    Reads the store's capture of ``http://<host>/robots.txt`` and of
    ``http://<host>/.well-known/tdmrep.json`` nearest ``ts`` (the store
    matches an address under either scheme), each only when it was captured
    within ``max_gap_days`` of ``ts``, and hands their status and text to
    ``signals.at_capture`` with the page's own headers and HTML. A file the
    store does not hold from then gives the outcome ``not_held``, which is
    neither an opt-out nor a clearance. Reads the store only; sends nothing.

    ``ValueError`` for a host that is not a bare host name, a ``ts`` that is
    not a readable date, or a ``max_gap_days`` that is not a number of at
    least 0.
    """
    if not isinstance(host, str) or not host.strip() or any(c in host for c in "/?#@ \t\r\n"):
        raise ValueError("host must be a bare host name")
    when = None if isinstance(ts, bool | float) else parse_date(ts)
    if when is None:
        raise ValueError("ts must be a readable date")
    if isinstance(max_gap_days, bool) or not isinstance(max_gap_days, int | float):
        raise ValueError("max_gap_days must be a number of at least 0")
    if not max_gap_days >= 0:
        raise ValueError("max_gap_days must be a number of at least 0")
    name = host.strip().lower()
    robots = _held_near(store, f"http://{name}{ROBOTS_PATH}", when, max_gap_days)
    tdmrep = _held_near(store, f"http://{name}{TDMREP_PATH}", when, max_gap_days)
    robots_status, robots_text = _status_and_text(robots)
    tdmrep_status, tdmrep_text = _status_and_text(tdmrep)
    return signals_module.at_capture(
        ts=to_ts14(when),
        robots_status=robots_status,
        robots_text=robots_text,
        tdmrep_status=tdmrep_status,
        tdmrep_text=tdmrep_text,
        page_headers=page_headers if isinstance(page_headers, Mapping) else list(page_headers),
        page_html=page_html,
    )


# ----------------------------------------------------------------------- git


def git_commit(package_dir: str | Path | None = None) -> str | None:
    """The commit of the source checkout pastsearch runs from, or None.

    Asks ``git rev-parse HEAD`` in the folder above the ``pastsearch``
    package, and answers only when that folder is the top of a git work tree,
    so an installed copy that merely sits inside some other repository gives
    None. None too when git is not installed, fails or takes too long. The
    answer is 40 or 64 hex characters. Runs one local command; no network.
    """
    package = Path(package_dir) if package_dir is not None else Path(__file__).resolve().parent
    top = package.parent
    try:
        done = subprocess.run(
            ["git", "-C", str(top), "rev-parse", "--show-toplevel", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if done.returncode != 0 or len(lines) != 2:
        return None
    try:
        if Path(lines[0]).resolve() != top.resolve():
            return None
    except OSError:
        return None
    commit = lines[1].strip().lower()
    if len(commit) not in (40, 64) or any(c not in "0123456789abcdef" for c in commit):
        return None
    return commit
