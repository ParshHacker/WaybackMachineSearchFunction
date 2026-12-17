"""DMOZ Open Directory dumps (content.rdf.u8) as dated topic evidence.

A DMOZ listing says that an editor filed a page under a topic by the day of
the dump. ``ingest`` reads a raw dump (plain or gzip) or a WARC file holding
one or more dumps, and hands one evidence row per listing (basis "listing",
label kind "dir", the topic path as label) to the writer in a single call.

It must never:

- build a tree of the dump: ``iter_pages`` streams line by line, and only the
  topic-to-catid map grows with the input;
- open a remote input, or let an excluded URL or a URL with user info through;
- merge duplicate (url, topic) pairs: the export aggregates them.
"""

from __future__ import annotations

import gzip
import html
import io
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from pastsearch import util
from pastsearch.sources import _common
from pastsearch.sources._common import IngestReport, Writer, make_row, refuse_remote, sha256_file

__all__ = [
    "EXTRACTOR_VERSION",
    "LICENCE",
    "SOURCE_ID",
    "DmozPage",
    "ingest",
    "iter_dumps",
    "iter_pages",
]

SOURCE_ID: str = "dmoz"
EXTRACTOR_VERSION: str = "pastsearch-dmoz/1"
LICENCE: str = "CC-BY-3.0"

# [M] content.rdf.u8 layout: <Topic r:id> blocks holding <catid>, then
# <ExternalPage about> blocks holding <d:Title>, <d:Description> and <topic>.
_TOKEN_RE = re.compile(
    r"<Topic\s+r:id=(?P<tq>[\"'])(?P<tid>.*?)(?P=tq)\s*(?P<tself>/?)>"
    r"|(?P<tend></Topic\s*>)"
    r"|<ExternalPage\s+about=(?P<pq>[\"'])(?P<purl>.*?)(?P=pq)\s*(?P<pself>/?)>"
    r"|(?P<pend></ExternalPage\s*>)"
    r"|<(?P<field>catid|d:Title|d:Description|topic)>"
)
_FIELD_KEYS = {
    "catid": "catid",
    "d:Title": "title",
    "d:Description": "description",
    "topic": "topic",
}
_MAX_PENDING_CHARS = 1 << 16
_DUMP_SUFFIXES = ("content.rdf.u8.gz", "content.rdf.u8")
_GZIP_MAGIC = b"\x1f\x8b"


@dataclass(frozen=True)
class DmozPage:
    """One listed page: its URL, DMOZ title and description, topic path and the topic's catid."""

    url: str
    title: str | None
    description: str | None
    topic: str
    catid: int | None


def _clean(text: str) -> str:
    """Unescape entities, collapse whitespace and strip."""
    return " ".join(html.unescape(text).split())


class _PageParser:
    """The state of one streaming pass over content.rdf.u8 lines."""

    def __init__(self, counts: dict[str, int] | None) -> None:
        self.counts = counts
        self.catids: dict[str, int] = {}
        self.topic: str | None = None
        self.page: dict[str, Any] | None = None
        self.pending: tuple[str, list[str], int] | None = None
        self.out: list[DmozPage] = []

    def feed(self, line: str) -> None:
        if self.pending is not None:
            tag, parts, size = self.pending
            close = f"</{tag}>"
            index = line.find(close)
            if index < 0:
                size += len(line)
                if size > _MAX_PENDING_CHARS:
                    self.pending = None  # an unclosed value: drop it, keep streaming
                else:
                    parts.append(line)
                    self.pending = (tag, parts, size)
                return
            parts.append(line[:index])
            self.pending = None
            self._set(tag, " ".join(parts))
            line = line[index + len(close) :]
        self._scan(line)

    def _scan(self, line: str) -> None:
        pos = 0
        while True:
            match = _TOKEN_RE.search(line, pos)
            if match is None:
                return
            pos = match.end()
            if match["tid"] is not None:
                self.topic = None if match["tself"] else _clean(match["tid"])
            elif match["tend"] is not None:
                self.topic = None
            elif match["purl"] is not None:
                if self.page is not None:
                    self._finish()
                url = _clean(match["purl"])
                self.page = {"url": url, "title": None, "description": None, "topic": None}
                if match["pself"]:
                    self._finish()
            elif match["pend"] is not None:
                if self.page is not None:
                    self._finish()
            else:
                tag = match["field"]
                close = f"</{tag}>"
                index = line.find(close, pos)
                if index < 0:
                    rest = line[pos:]
                    self.pending = (tag, [rest], len(rest))
                    return
                self._set(tag, line[pos:index])
                pos = index + len(close)

    def _set(self, tag: str, raw: str) -> None:
        value = _clean(raw)
        key = _FIELD_KEYS[tag]
        if key == "catid":
            if self.topic is not None and value.isdigit():
                self.catids[self.topic] = int(value)
            return
        if self.page is not None:
            self.page[key] = value or None

    def _finish(self) -> None:
        page, self.page = self.page, None
        if page is None:
            return
        topic = page["topic"]
        if not topic:
            _common._bump(self.counts, "malformed")
            return
        self.out.append(
            DmozPage(
                url=page["url"],
                title=page["title"],
                description=page["description"],
                topic=topic,
                catid=self.catids.get(topic),
            )
        )


def iter_pages(lines: Iterable[bytes], counts: dict[str, int] | None = None) -> Iterator[DmozPage]:
    """Yield each ExternalPage of a content.rdf.u8 stream as soon as its closing tag is read.

    ``lines`` are the dump's raw lines, decoded here as UTF-8 with
    errors="replace". A value may run over several lines up to its closing
    tag; values are HTML-unescaped with whitespace collapsed. A page without
    a topic is skipped and counted as "malformed" in ``counts`` when given.
    catid is the recorded catid of the page's topic (from an earlier Topic
    block), or None. A line that is not bytes or str raises ValueError.
    """
    parser = _PageParser(counts)
    for raw in lines:
        if isinstance(raw, bytes):
            line = raw.decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            line = raw
        else:
            raise ValueError(f"lines must be bytes, got {type(raw).__name__}")
        parser.feed(line)
        if parser.out:
            pages, parser.out = parser.out, []
            yield from pages


class _Prefixed(io.RawIOBase):
    """A readable stream that gives ``head`` first and then the rest of ``stream``."""

    def __init__(self, head: bytes, stream: IO[bytes]) -> None:
        super().__init__()
        self._head = head
        self._stream = stream

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer)
        if self._head:
            size = min(len(view), len(self._head))
            view[:size] = self._head[:size]
            self._head = self._head[size:]
            return size
        data = self._stream.read(len(view))
        if not data:
            return 0
        view[: len(data)] = data
        return len(data)


def _payload_lines(stream: IO[bytes]) -> Iterator[bytes]:
    head = stream.read(2)
    reader = io.BufferedReader(_Prefixed(head, stream))
    if head == _GZIP_MAGIC:
        with gzip.GzipFile(fileobj=reader, mode="rb") as unzipped:
            yield from unzipped
    else:
        yield from reader


def _is_warc(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(".warc") or lower.endswith(".warc.gz")


def _warc_dumps(path: str, counts: dict[str, int] | None) -> Iterator[tuple[str, Iterator[bytes]]]:
    from warcio.archiveiterator import ArchiveIterator

    seen: set[str] = set()
    with open(path, "rb") as handle:
        for record in ArchiveIterator(handle):
            uri = (record.rec_headers.get_header("WARC-Target-URI") or "").strip()
            if not uri.endswith(_DUMP_SUFFIXES):
                continue
            if record.rec_type == "revisit":
                _common._bump(counts, "revisit")
                continue
            if record.rec_type != "response":
                continue
            digest = (record.rec_headers.get_header("WARC-Payload-Digest") or "").strip()
            if digest and digest in seen:
                _common._bump(counts, "duplicate_payload")
                continue
            iso = util.to_iso(record.rec_headers.get_header("WARC-Date"))
            if iso is None:
                _common._bump(counts, "malformed")
                continue
            if digest:
                seen.add(digest)
            # Decided by the gzip magic bytes, not by the ".gz" name alone: warcio
            # already undoes a Content-Encoding, and a decoded body is not gzip.
            yield iso[:10], _payload_lines(record.content_stream())


def _raw_dump(path: str, snapshot_date: str) -> Iterator[tuple[str, Iterator[bytes]]]:
    opener: Callable[..., IO[bytes]] = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rb") as handle:
        yield snapshot_date, iter(handle)


def iter_dumps(
    path: str | os.PathLike[str],
    snapshot_date: str | None = None,
    counts: dict[str, int] | None = None,
) -> Iterator[tuple[str, Iterator[bytes]]]:
    """Yield (snapshot day "YYYY-MM-DD", line iterator) for each DMOZ dump in a local file.

    A ".warc" or ".warc.gz" path is read with warcio: response records whose
    WARC-Target-URI ends with "content.rdf.u8.gz" or "content.rdf.u8" are
    dumps, dated by their WARC-Date. Revisits ("revisit"), a repeat of a
    WARC-Payload-Digest already seen in the file ("duplicate_payload", the
    first in file order is kept) and an unreadable WARC-Date ("malformed")
    are skipped and counted in ``counts`` when given. A gzip payload is
    decompressed. Passing snapshot_date for a WARC raises ValueError.

    Any other path is one raw dump (".gz" read through gzip), and
    snapshot_date, a real "YYYY-MM-DD" day, is required (ValueError).
    Remote paths are refused. Arguments are checked when this is called;
    files are opened lazily, and each line iterator must be read before the
    next dump is asked for.
    """
    refuse_remote(path)
    name = os.fspath(path)
    if _is_warc(name):
        if snapshot_date is not None:
            raise ValueError("snapshot_date is read from the WARC record; do not pass it")
        return _warc_dumps(name, counts)
    if snapshot_date is None:
        raise ValueError("snapshot_date (YYYY-MM-DD) is required for a raw DMOZ dump")
    return _raw_dump(name, _common._check_day(snapshot_date, "snapshot_date"))


def ingest(
    path: str | os.PathLike[str],
    data_root: str | os.PathLike[str],
    *,
    is_excluded: Callable[[str, object], bool],
    snapshot_date: str | None = None,
    writer: Writer | None = None,
    input_sha256: str | None = None,
) -> IngestReport:
    """Read a local DMOZ dump (raw, gzip or WARC) and hand its listings to the writer once.

    Each listed page becomes one row: evidence_date the dump's day, basis
    "listing", label the topic path, label kind "dir", count 1, the DMOZ
    title and description, source_item "dmoz:<catid>" (or None). A URL that
    make_row refuses counts as "bad_url"; ``is_excluded(url, None)`` True
    counts as "excluded". The writer (default: the evidence Parquet writer)
    is called exactly once, with a lazy stream of every row, and its return
    value becomes the report's files. input_sha256 is computed from the file
    unless given. Remote paths, a bad snapshot_date (see ``iter_dumps``), a
    writer or is_excluded that is not callable, or a malformed input_sha256
    raise ValueError.
    """
    refuse_remote(path)
    _common._check_callable(is_excluded, "is_excluded")
    if writer is not None:
        _common._check_callable(writer, "writer")
    _common._check_sha(input_sha256)
    root = Path(data_root)
    report = IngestReport(
        source_id=SOURCE_ID,
        input_name=Path(os.fspath(path)).name,
        input_sha256="",
        extractor_version=EXTRACTOR_VERSION,
    )
    dumps = iter_dumps(path, snapshot_date, report.skipped)
    sha = input_sha256 or sha256_file(path)
    report.input_sha256 = sha

    def candidates() -> Iterator[dict[str, Any] | None]:
        for day, lines in dumps:
            for page in iter_pages(lines, report.skipped):
                yield make_row(
                    url=page.url,
                    evidence_date=day,
                    evidence_basis="listing",
                    label=page.topic,
                    label_kind="dir",
                    count=1,
                    title=page.title,
                    description=page.description,
                    source_id=SOURCE_ID,
                    source_item=None if page.catid is None else f"dmoz:{page.catid}",
                    licence=LICENCE,
                    input_sha256=sha,
                    extractor_version=EXTRACTOR_VERSION,
                )

    chosen = writer or _common.default_writer
    files = chosen(_common._accepted(candidates(), report, is_excluded), root, SOURCE_ID, sha)
    report.files = list(files)
    return report
