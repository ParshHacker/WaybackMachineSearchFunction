"""Bulk ingest: index the operator's own WARC and ARC files in place (BUILD2_NOTES decision 12).

``ingest_warc(app, root, input_id=...)`` walks a folder the operator listed in
``cfg.external_warc_roots`` and stores every HTML page of every WARC or ARC
file under it with ``Store.add_indexed_page``. Nothing is copied: a page row
points at its record in the operator's own file (``@<root id>/<path>``), and
``Store.read_warc_record`` reads it from there.

Rules (contract section 10):

- **A declared input is required.** The folder is one input of the store's
  inputs registry, with a source id (``bulk`` or ``commoncrawl``) and a
  licence. A new input must name both, or the run is refused before anything
  is written (``InputNotDeclared``). A declared input must be run on its own
  folder, with the source and licence it was declared with.
- **Common Crawl is recognised by its warcinfo record** (``isPartOf: CC-MAIN-...``,
  or an ``operator:`` or ``publisher:`` line naming Common Crawl). Pages from such
  a file get ``source="commoncrawl"``; any other file gives the input's own
  source. An ARC file is never recognised.
- **HTML only.** Only ``response`` records with HTTP status 200 and a
  Content-Type in ``HTML_TYPES`` become pages; the charset of that
  Content-Type decodes the page (DECISIONS.md, Extraction).
- **Exclusions** are checked for every record, at its own capture time.
- **Resumable.** A file read to its end gets a done marker in store meta; a
  later run skips a file whose size and modification time still match it. An
  interrupted file is read again from the start, and the store's digest
  de-duplication keeps its pages from doubling.
- **No network.** This module never touches ``app.net``.

Choices this module makes where the contract is silent (each is reported):

- ``records`` counts the ``response`` records read, so that for a file read to
  its end ``records == pages_added + pages_existing + excluded + not_html +
  bad_records``.
- ``bad_records`` (an extra report key) counts the response records that could
  not be used: no usable ``http(s)`` URL, no readable ``WARC-Date``, an address
  the exclusion ledger cannot key (it raises ``ValueError``, for example for a
  port of 99999; such a record cannot be shown to be outside every exclusion,
  so it is never stored, and it must not stop the run), or an HTML body over
  ``cfg.max_body_bytes`` (the same page-size limit the network uses; a larger
  body is not read into memory, and a cut body would give a false digest).
- **Only a warcinfo record that comes before the file's first response record
  decides the source.** The file is read once, front to back, so a page
  already stored cannot be relabelled by a warcinfo found after it. Common
  Crawl files open with their warcinfo record.
- **A torn file is detected, not trusted.** warcio stops quietly at a gzip
  member that was cut short. A record whose body ends before its declared
  length, or bytes after the last whole record that are not blank, make the
  file an error (``EOFError``), with no marker.
- **What stops the run and what does not.** A file that cannot be read, a page
  that extraction fails on, or a page the store refuses with ``ValueError``
  is one file's error: it goes into ``errors`` and the run goes on. A failure of
  the store itself (``sqlite3.Error``, a root that is no longer configured) or
  of the exclusion ledger (which fails closed with ``RuntimeError``) propagates:
  every later file would fail the same way, and an exclusion must never be
  skipped. Files already done keep their markers, so the next run resumes.
- Sub-folders that are symbolic links are not followed (no loops); a linked
  file is read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from warcio.archiveiterator import ArchiveIterator
from warcio.limitreader import LimitReader

from pastsearch.extract import decode_html, extract
from pastsearch.models import Page, date_basis_for
from pastsearch.store import StoredRecordUnreadable
from pastsearch.util import host_of, sha1_b32, to_iso

if TYPE_CHECKING:
    from pastsearch.app import App

__all__ = [
    "ARC_SUFFIXES",
    "BULK_SOURCES",
    "DONE_KEY_PREFIX",
    "HTML_TYPES",
    "WARC_SUFFIXES",
    "InputNotDeclared",
    "done_key",
    "ingest_warc",
    "is_common_crawl_warcinfo",
]

HTML_TYPES = ("text/html", "application/xhtml+xml")
WARC_SUFFIXES = (".warc.gz", ".warc", ".arc.gz", ".arc")
ARC_SUFFIXES = (".arc.gz", ".arc")
BULK_SOURCES = ("bulk", "commoncrawl")
DONE_KEY_PREFIX = "bulk_done:"

# How much of a warcinfo payload is read to recognise Common Crawl (it is a few lines).
WARCINFO_MAX_BYTES = 65536
# How much of a file after its last whole record is read to tell blank padding from a torn record.
_TAIL_MAX_BYTES = 4096

# The store's own rule for input ids (store.Inputs.register), checked here first so
# that a bad id is refused before the folder is registered as a root.
_INPUT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,63}")
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

# What a file is doing when something fails, and the fixed phrase of its ``errors``
# entry (never a path, never a URL). A failure while the ledger is asked has no
# phrase: it is never one file's error.
_READ, _LEDGER, _EXTRACT, _STORE = "read", "ledger", "extract", "store"
_READ_FAILED = "the file could not be read to the end"
_PHRASES = {
    _READ: _READ_FAILED,
    _EXTRACT: "a page in the file could not be extracted",
    _STORE: "a page from the file could not be stored",
}

_COUNT_KEYS = ("records", "pages_added", "pages_existing", "excluded", "not_html", "bad_records")


class InputNotDeclared(ValueError):
    """A run named an input that is not declared and did not give its source id and licence.

    Its ``error_kind`` is ``bad_request``, so an envelope reports it as one with
    its text, which is fixed and names nothing of the install. Nothing has
    been written when it is raised.
    """

    error_kind = "bad_request"


@dataclass
class _Counts:
    """One file's counts (see ``ingest_warc`` for what each means)."""

    records: int = 0
    pages_added: int = 0
    pages_existing: int = 0
    excluded: int = 0
    not_html: int = 0
    bad_records: int = 0

    def as_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in _COUNT_KEYS}


class _FileFailed(Exception):
    """One file could not be ingested; ``text`` is its ``errors`` entry (no path)."""

    def __init__(self, text: str, counts: _Counts, source_id: str) -> None:
        super().__init__(text)
        self.text = text
        self.counts = counts
        self.source_id = source_id


# ------------------------------------------------------------------ helpers


def done_key(input_id: str, rel_path: str) -> str:
    """The store meta key of one file's done marker: ``bulk_done:<input id>:<relative path>``.

    ``rel_path`` is the file's path below the input's folder, with forward
    slashes. Pure; never raises.
    """
    return f"{DONE_KEY_PREFIX}{input_id}:{rel_path}"


def is_common_crawl_warcinfo(payload: bytes | str) -> bool:
    """True when a warcinfo payload says its file is from Common Crawl.

    That is a line ``isPartOf: CC-MAIN-...``, or a line ``operator:`` or
    ``publisher:`` whose value contains ``Common Crawl``; field names and
    values are compared without regard to case. Bytes are read as UTF-8 (bad
    bytes replaced). Pure; never raises for text or bytes.
    """
    text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    for line in text.splitlines():
        name, colon, value = line.partition(":")
        if not colon:
            continue
        field_name, field_value = name.strip().lower(), value.strip()
        if field_name == "ispartof" and field_value.upper().startswith("CC-MAIN-"):
            return True
        if field_name in ("operator", "publisher") and "common crawl" in field_value.lower():
            return True
    return False


def _folder(root: object) -> Path:
    """``root`` as an absolute folder path, written as the store writes roots; else ValueError."""
    if not isinstance(root, str | os.PathLike):
        raise ValueError(f"root must be a path to a folder, got {type(root).__name__}")
    text = os.fspath(root)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("root must be a path to a folder")
    folder = Path(os.path.abspath(os.path.expanduser(text.strip())))
    if not folder.is_dir():
        raise ValueError("root must be an existing folder")
    return folder


def _known_root_id(app: App, folder: Path) -> int | None:
    """The id under which ``folder`` is registered as an external root, or None. Writes nothing."""
    wanted = os.path.normcase(str(folder))
    for row in app.store.warc_roots():
        if os.path.normcase(str(row["path"])) == wanted:
            return int(row["id"])
    return None


def _declare(
    app: App,
    folder: Path,
    input_id: str,
    source_id: str | None,
    licence: str | None,
    licence_evidence: str,
) -> tuple[int, str]:
    """Check or declare the input; returns ``(root id, declared source id)`` (contract 10, step 1)."""
    store = app.store
    declared = store.inputs.get(input_id)
    if declared is not None:
        if declared["kind"] != "warc_root":
            raise ValueError("that input is not declared as a folder of WARC or ARC files")
        if source_id is not None and source_id != declared["source_id"]:
            raise ValueError("that input is declared with a different source id")
        if licence is not None and licence.strip() != declared["licence"]:
            raise ValueError("that input is declared with a different licence")
        if _known_root_id(app, folder) != declared["root_id"]:
            raise ValueError("that input is declared for another root")
        # The folder is registered already: this only checks it is still configured.
        return store.register_warc_root(folder), str(declared["source_id"])
    if source_id is None or licence is None:
        raise InputNotDeclared("declare the input first: give its source id and licence")
    if source_id not in BULK_SOURCES:
        raise ValueError(f"the source id of a WARC or ARC folder must be one of {BULK_SOURCES}")
    if _INPUT_ID_RE.fullmatch(input_id) is None:
        raise ValueError(
            "an input id must be 1 to 64 characters of a-z, 0-9, '_', '.' and '-', "
            "starting with a letter or digit"
        )
    if not licence.strip():
        raise ValueError("licence must not be empty")
    root_id = store.register_warc_root(folder)
    store.inputs.register(
        input_id,
        kind="warc_root",
        source_id=source_id,
        licence=licence,
        licence_evidence=licence_evidence,
        root_id=root_id,
    )
    return root_id, source_id


def _warc_files(folder: Path) -> list[tuple[str, Path]]:
    """Every WARC or ARC file under ``folder``: ``(relative path with /, path)``, sorted by the former."""
    found: list[tuple[str, Path]] = []
    for dirpath, _dirnames, filenames in os.walk(folder):  # linked sub-folders are not entered
        base = Path(dirpath)
        for name in filenames:
            if not name.lower().endswith(WARC_SUFFIXES):
                continue
            path = base / name
            if path.is_file():
                found.append((path.relative_to(folder).as_posix(), path))
    found.sort(key=lambda item: item[0])
    return found


def _same_file(marker: object, info: os.stat_result) -> bool:
    """True when a done marker records exactly this size and modification time."""
    return (
        isinstance(marker, dict)
        and marker.get("size") == info.st_size
        and marker.get("mtime_ns") == info.st_mtime_ns
    )


def _now_iso(app: App) -> str:
    """The app's wall-clock time as ISO-8601 UTC (Unix seconds converted first, contract 3.1)."""
    return to_iso(datetime.fromtimestamp(app.wall_clock(), UTC)) or ""


def _finish_record(iterator: ArchiveIterator, record: Any) -> tuple[int, int]:
    """Read the rest of the current record; returns its offset and the offset just past it.

    Raises ``EOFError`` when the file ended before the record's declared length
    (a torn record), which warcio itself lets pass.
    """
    offset = int(iterator.get_record_offset())  # reads the record to its end first
    length = int(iterator.get_record_length())
    stream = getattr(record, "raw_stream", None)
    if isinstance(stream, LimitReader) and stream.limit > 0:
        raise EOFError("the file ends inside a record")
    return offset, offset + length


def _check_tail(path: Path, end: int) -> None:
    """``EOFError`` when what follows the last whole record is not blank (a cut gzip member)."""
    with open(path, "rb") as handle:
        handle.seek(end)
        rest = handle.read(_TAIL_MAX_BYTES)
    if rest.strip(b"\r\n \t"):
        raise EOFError("the file ends inside a record")


def _html_type(record: Any) -> str | None:
    """The record's Content-Type when it is an HTTP 200 HTML response, else None."""
    headers = record.http_headers
    if headers is None:
        return None
    status = str(headers.get_statuscode() or "").strip()
    content_type = headers.get_header("Content-Type") or ""
    if status != "200" or content_type.split(";", 1)[0].strip().lower() not in HTML_TYPES:
        return None
    return content_type


def _is_excluded(app: App, url: str, capture_ts: str) -> bool | None:
    """Whether the ledger excludes ``url`` at ``capture_ts``; None when it cannot key the URL.

    The ledger raises ``ValueError`` for an address it cannot read (a port that
    is not a number from 0 to 65535, say), which a crawl can hold. Such a record
    cannot be shown to lie outside every exclusion, so it is never stored (fail
    closed, as ``ExclusionLedger.filter`` drops it), and it must not stop the
    run either. A ledger that fails closed (``RuntimeError``) propagates.
    """
    try:
        return bool(app.exclusions.is_excluded(url, capture_ts))
    except ValueError:
        return None


def _target(record: Any) -> tuple[str | None, str | None]:
    """``(url, capture_ts)`` of a record: an http(s) URL with a host, and an ISO time; None if unusable."""
    raw_url = (record.rec_headers.get_header("WARC-Target-URI") or "").strip().strip("<>").strip()
    url = raw_url if _HTTP_URL_RE.match(raw_url) and host_of(raw_url) else None
    raw_date = (record.rec_headers.get_header("WARC-Date") or "").strip()
    capture_ts = to_iso(raw_date) if raw_date else None
    return url, capture_ts


# ---------------------------------------------------------------- one file


def _read_file(
    app: App, path: Path, rel: str, *, root_id: int, input_id: str, declared_source: str
) -> tuple[_Counts, str]:
    """Index one file; returns its counts and the source its pages got.

    Raises ``_FileFailed`` for a file that cannot be read to its end, a page
    that extraction fails on, or a page the store refuses with ``ValueError``.
    Any other failure of the store or the ledger propagates unchanged.
    """
    counts = _Counts()
    source = declared_source
    decided = rel.lower().endswith(ARC_SUFFIXES)  # an ARC file is never recognised
    limit = int(app.cfg.max_body_bytes)
    stage = _READ
    try:
        end = 0
        with open(path, "rb") as handle:
            iterator = ArchiveIterator(handle, arc2warc=True)
            for record in iterator:
                stage = _READ
                take: tuple[str, str, str, bytes] | None = None  # url, capture, type, body
                if record.rec_type == "warcinfo" and not decided:
                    decided = True
                    if is_common_crawl_warcinfo(record.content_stream().read(WARCINFO_MAX_BYTES)):
                        source = "commoncrawl"
                elif record.rec_type == "response":
                    decided = True  # a warcinfo after the first page cannot relabel it
                    counts.records += 1
                    content_type = _html_type(record)
                    url, capture_ts = _target(record)
                    if content_type is None:
                        counts.not_html += 1
                    elif url is None or capture_ts is None:
                        counts.bad_records += 1
                    else:
                        stage = _LEDGER
                        excluded = _is_excluded(app, url, capture_ts)
                        if excluded is None:
                            counts.bad_records += 1
                        elif excluded:
                            counts.excluded += 1
                        else:
                            stage = _READ
                            body = record.content_stream().read(limit + 1)
                            if len(body) > limit:
                                counts.bad_records += 1
                            else:
                                take = (url, capture_ts, content_type, body)
                stage = _READ
                offset, end = _finish_record(iterator, record)  # a torn record is never stored
                if take is None:
                    continue
                url, capture_ts, content_type, body = take
                stage = _EXTRACT
                ex = extract(decode_html(body, content_type), url, capture_ts)
                stage = _STORE
                page = Page(
                    url=url,
                    host=host_of(url),
                    title=ex.title,
                    source=source,
                    capture_ts=capture_ts,
                    dateline=ex.dateline,
                    date_basis=date_basis_for(ex.dateline, capture_ts),
                    digest=sha1_b32(body),
                )
                _, created = app.store.add_indexed_page(
                    page,
                    ex.text,
                    root_id=root_id,
                    rel_path=rel,
                    offset=offset,
                    outlinks=ex.outlinks,
                    blogroll=ex.blogroll,
                    input_id=input_id,
                )
                if created:
                    counts.pages_added += 1
                else:
                    counts.pages_existing += 1
        stage = _READ
        _check_tail(path, end)
    except Exception as exc:
        if stage in (_READ, _EXTRACT) or (
            stage == _STORE
            and isinstance(exc, ValueError)
            and not isinstance(exc, StoredRecordUnreadable)
        ):
            raise _FileFailed(f"{type(exc).__name__}: {_PHRASES[stage]}", counts, source) from exc
        raise
    return counts, source


# --------------------------------------------------------------- the run


def ingest_warc(
    app: App,
    root: str | os.PathLike[str],
    *,
    input_id: str,
    source_id: str | None = None,
    licence: str | None = None,
    licence_evidence: str = "",
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Index every WARC and ARC file under ``root`` in place, as the declared input ``input_id``.

    **Declaring.** When ``input_id`` is already declared, it must be a folder
    input (kind ``warc_root``) whose folder is ``root``, and any ``source_id``
    or ``licence`` given must equal the declared one. When it is new, both
    ``source_id`` (one of ``BULK_SOURCES``) and ``licence`` are required; the
    folder is registered with ``store.register_warc_root`` and the input with
    ``store.inputs.register``. ``root`` must be an existing folder in or under
    one of ``cfg.external_warc_roots``.

    **Files.** Every file under ``root`` (recursively; linked sub-folders are
    not entered) whose lower-cased name ends with one of ``WARC_SUFFIXES``,
    in the sorted order of its path relative to ``root`` (with ``/``). A file
    whose done marker (``done_key``) records its present size and
    modification time is skipped. A file read to its end gets a marker
    ``{"size", "mtime_ns", "records", "pages", "done_at"}``; a file that
    fails gets none and is read again, from the start, by the next run.

    **Records.** Read with warcio (``arc2warc=True``). Only ``response``
    records count. One with HTTP status 200 and a Content-Type in
    ``HTML_TYPES``, an ``http(s)`` ``WARC-Target-URI`` that the exclusion
    ledger can key and a readable ``WARC-Date``, not excluded by
    ``app.exclusions`` at that time, and a body of at most
    ``cfg.max_body_bytes``, is extracted (decoded with its Content-Type) and
    stored with ``store.add_indexed_page`` (its digest is the SHA-1 of the
    body, its ``input_id`` this input, its source ``"commoncrawl"`` when a
    warcinfo record before the file's first response says so, else the
    input's).

    **Returns** the report ``{"input_id", "root_id", "source_id", "files_seen",
    "files_done", "files_skipped", "records", "pages_added", "pages_existing",
    "excluded", "not_html", "bad_records", "errors"}``. ``records`` counts the
    response records read; ``pages_added`` the new page rows and
    ``pages_existing`` the pages the store held already (by digest);
    ``excluded``, ``not_html`` and ``bad_records`` the response records left
    out for each reason. The counts include what a failed file gave before it
    failed. ``errors`` is ``[{"file": <relative path>, "error": "<exception
    class>: <fixed phrase>"}]``, never a full path or a URL. ``progress``, when
    given, is called after each file with ``{"file", "status" ("done",
    "skipped" or "error"), "source_id", <the six counts>, "error"}``.

    **Raises** ``InputNotDeclared`` (a ``ValueError``) for a new input without
    its source id and licence, and ``ValueError`` for any other bad argument
    or declaration (a root that is not an existing, configured folder, a
    source id outside ``BULK_SOURCES``, a source id or licence that differs
    from the declared one, a declared input of another folder or kind); in
    those cases nothing is ingested, and for a refused or undeclared input
    nothing is written. A failure of the store itself (``sqlite3.Error``,
    ``StoredRecordUnreadable``) or of the exclusion ledger (``RuntimeError``)
    stops the run and propagates; files finished before it keep their
    markers. An exception raised by ``progress`` propagates the same way.

    **Never** makes a network request or touches ``app.net``, never copies,
    moves or writes the operator's files, and never stores an excluded
    record or a record cut short in a torn file.
    """
    if not isinstance(input_id, str):
        raise ValueError(f"input_id must be text, got {type(input_id).__name__}")
    for name, value in (("source_id", source_id), ("licence", licence)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be text or None, got {type(value).__name__}")
    if not isinstance(licence_evidence, str):
        raise ValueError(f"licence_evidence must be text, got {type(licence_evidence).__name__}")
    if progress is not None and not callable(progress):
        raise ValueError("progress must be a function or None")
    folder = _folder(root)
    root_id, declared_source = _declare(app, folder, input_id, source_id, licence, licence_evidence)

    files = _warc_files(folder)
    report: dict[str, Any] = {
        "input_id": input_id,
        "root_id": root_id,
        "source_id": declared_source,
        "files_seen": len(files),
        "files_done": 0,
        "files_skipped": 0,
        **dict.fromkeys(_COUNT_KEYS, 0),
        "errors": [],
    }

    def tell(rel: str, status: str, counts: _Counts, source: str | None, error: str | None) -> None:
        if progress is not None:
            progress(
                {
                    "file": rel,
                    "status": status,
                    "source_id": source,
                    **counts.as_dict(),
                    "error": error,
                }
            )

    for rel, path in files:
        key = done_key(input_id, rel)
        try:
            info = path.stat()
        except OSError as exc:
            text = f"{type(exc).__name__}: {_READ_FAILED}"
            report["errors"].append({"file": rel, "error": text})
            tell(rel, "error", _Counts(), None, text)
            continue
        if _same_file(app.store.meta_get(key), info):
            report["files_skipped"] += 1
            tell(rel, "skipped", _Counts(), None, None)
            continue
        try:
            counts, source = _read_file(
                app, path, rel, root_id=root_id, input_id=input_id, declared_source=declared_source
            )
        except _FileFailed as failed:
            for name, number in failed.counts.as_dict().items():
                report[name] += number
            report["errors"].append({"file": rel, "error": failed.text})
            tell(rel, "error", failed.counts, failed.source_id, failed.text)
            continue
        app.store.meta_set(
            key,
            {
                "size": info.st_size,
                "mtime_ns": info.st_mtime_ns,
                "records": counts.records,
                "pages": counts.pages_added + counts.pages_existing,
                "done_at": _now_iso(app),
            },
        )
        report["files_done"] += 1
        for name, number in counts.as_dict().items():
            report[name] += number
        tell(rel, "done", counts, source, None)
    return report
