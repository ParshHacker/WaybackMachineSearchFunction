"""Archive-side extraction: link and title facts from local WARC, ARC and WAT files, never text.

This job is meant to run where the crawl files are, typically on the Archive's
side, sharded over many machines. For every 2xx HTML response it writes one
row of facts: the URL and its urlkey guess, the capture timestamp and payload
digest, the title, the declared or guessed language, the dateline and its
basis, and the outlinks with their anchor text (``ROW_COLUMNS``). No row ever
holds the page's text.

``extract_file(path)`` reads one file lazily. ``run(inputs, out_dir,
shard=(i, n))`` processes the inputs of one shard: each input becomes
``out_dir/rows/<sha1(basename)[:16]>.parquet`` and, once that file is in
place, ``out_dir/done/<sha1(basename)>.done``, so a rerun skips finished inputs
and redoes an input that was cut off. Records that give no row are counted
under ``SKIP_REASONS``.

Nothing here uses the network: every path is local only, and a path holding
``://`` is refused before anything is opened. The job has no exclusion ledger of
its own, because it runs on the Archive's files under the Archive's own
exclusions; rows made from an operator's local files must pass the exclusion
ledger before anything is built from them.

Run from the command line:

    python -m pastsearch.topicindex.extract_job --inputs LIST --out DIR --shard i/n

LIST is a text file with one local path per line; blank lines and lines
starting with ``#`` are ignored, and a relative path is read from the current
folder.

[M] The WAT JSON key paths for the record type, status, title, base and links
are as recalled from Common Crawl's WAT files; check them against a real sample.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urldefrag, urljoin, urlsplit

import duckdb
import lxml.etree
import lxml.html
from warcio.archiveiterator import ArchiveIterator
from warcio.exceptions import ArchiveLoadFailed
from warcio.statusandheaders import StatusAndHeadersParserException

from pastsearch import extract, models, surt, util

__all__ = [
    "EXTRACTOR_VERSION",
    "MAX_ANCHOR_CHARS",
    "MAX_OUTLINKS",
    "MAX_PAYLOAD_BYTES",
    "ROW_COLUMNS",
    "SKIP_REASONS",
    "extract_file",
    "input_kind",
    "main",
    "run",
    "shard_of",
]

EXTRACTOR_VERSION: str = "pastsearch-extract-job/1"
ROW_COLUMNS: tuple[str, ...] = (
    "url",
    "urlkey_guess",
    "timestamp",
    "digest",
    "title",
    "lang",
    "dateline",
    "date_basis",
    "outlinks",
    "input_name",
    "input_offset",
    "extractor_version",
)
MAX_OUTLINKS: int = 1000
MAX_ANCHOR_CHARS: int = 200
MAX_PAYLOAD_BYTES: int = 5_000_000
SKIP_REASONS: tuple[str, ...] = ("not_response", "not_2xx", "not_html", "too_large", "unreadable")

_COLUMN_TYPES: dict[str, str] = {
    "url": "VARCHAR",
    "urlkey_guess": "VARCHAR",
    "timestamp": "VARCHAR",
    "digest": "VARCHAR",
    "title": "VARCHAR",
    "lang": "VARCHAR",
    "dateline": "VARCHAR",
    "date_basis": "VARCHAR",
    "outlinks": "STRUCT(target_url VARCHAR, target_urlkey VARCHAR, anchor VARCHAR)[]",
    "input_name": "VARCHAR",
    "input_offset": "BIGINT",
    "extractor_version": "VARCHAR",
}
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_STATUS_2XX_RE = re.compile(r"2[0-9]{2}")
_SHARD_RE = re.compile(r"([0-9]+)/([0-9]+)")
_MAX_URL_CHARS = 2048
# A WAT title is cut like extract's own titles, so both kinds of input give titles alike.
_MAX_TITLE_CHARS = 500
_READ_CHUNK = 1 << 16
# C0 controls other than tab, newline and carriage return: libxml2 refuses them.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# lxml refuses a str that carries an XML declaration with an encoding, as XHTML pages do.
_XML_DECLARATION_RE = re.compile(r"\A\s*<\?xml[^>]*\?>")
# What reading one record can raise when the record is broken; such a record is "unreadable".
_RECORD_ERRORS: tuple[type[Exception], ...] = (
    ArchiveLoadFailed,
    StatusAndHeadersParserException,
    OSError,
    EOFError,
    ValueError,
    zlib.error,
)


# ------------------------------------------------------------------ inputs


def _local(path: object, what: str) -> Path:
    """A local path; refuses a remote one (``://``) before anything is opened."""
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{what} must be a path, not {type(path).__name__}")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError(f"{what} must be a text path, not bytes")
    if "://" in text:
        raise ValueError(f"remote inputs are refused: {text[:80]}")
    if not text.strip():
        raise ValueError(f"{what} is empty")
    return Path(text)


def input_kind(path: str | os.PathLike[str]) -> str:
    """``"wat"``, ``"arc"`` or ``"warc"``, decided by the file name alone (case ignored).

    ``*.wat``, ``*.wat.gz`` and ``*.warc.wat.gz`` are WAT; ``*.arc`` and
    ``*.arc.gz`` are ARC; ``*.warc`` and ``*.warc.gz`` are WARC. Raises
    ValueError for any other name and for a remote path. Opens nothing.
    """
    name = _local(path, "input").name.lower()
    if name.endswith((".wat", ".wat.gz")):
        return "wat"
    if name.endswith((".arc", ".arc.gz")):
        return "arc"
    if name.endswith((".warc", ".warc.gz")):
        return "warc"
    raise ValueError(f"not a WARC, ARC or WAT file name: {name}")


def shard_of(name: str, n: int) -> int:
    """The shard of an input: ``int(sha1(name).hexdigest(), 16) % n``.

    ``name`` is the input's basename. Raises ValueError when n is below 1 or
    name is not a string.
    """
    if not isinstance(name, str):
        raise ValueError(f"name must be a string, not {type(name).__name__}")
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"the shard count must be an integer of at least 1, not {n!r}")
    return int(hashlib.sha1(name.encode("utf-8")).hexdigest(), 16) % n


# ------------------------------------------------------------------ reading records


def _read_limited(stream: BinaryIO, limit: int) -> bytes | None:
    """At most ``limit`` bytes of the stream, or None when it holds more."""
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = stream.read(min(_READ_CHUNK, limit + 1 - size))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


def _media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _is_2xx(status: object) -> bool:
    return isinstance(status, (str, int)) and bool(_STATUS_2XX_RE.fullmatch(str(status).strip()))


def _payload_digest(header: object) -> str | None:
    """A WARC-Payload-Digest without its ``sha1:`` prefix; None when absent or not SHA-1."""
    if not isinstance(header, str) or not header.strip():
        return None
    text = header.strip()
    if ":" in text:
        algorithm, _, value = text.partition(":")
        if algorithm.strip().lower() != "sha1":
            return None
        text = value.strip()
    return text or None


def _urlkey(url: str) -> str | None:
    try:
        return surt.urlkey_guess(url)
    except ValueError:
        return None


def _target_uri(value: object) -> str:
    return value.strip().strip("<>").strip() if isinstance(value, str) else ""


def _clean_links(pairs: Iterable[tuple[object, object]], base: str) -> list[dict[str, Any]]:
    """Outlinks from (href, anchor text) pairs, in order, under the rules of ``extract_file``."""
    links: list[dict[str, Any]] = []
    for href, text in pairs:
        if len(links) >= MAX_OUTLINKS:
            break
        if not isinstance(href, str):
            continue
        try:
            target, _ = urldefrag(urljoin(base, href.strip()))
            parts = urlsplit(target)
        except ValueError:
            continue
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            continue
        if len(target) > _MAX_URL_CHARS:
            continue
        anchor = " ".join(text.split())[:MAX_ANCHOR_CHARS] if isinstance(text, str) else ""
        links.append({"target_url": target, "target_urlkey": _urlkey(target), "anchor": anchor})
    return links


def _html_outlinks(html: str, url: str) -> list[dict[str, Any]]:
    """The ``a[@href]`` links of a page, from a parse of their own; [] when parsing fails."""
    markup = _XML_DECLARATION_RE.sub("", _CONTROL_RE.sub("", html), count=1)
    try:
        root = lxml.html.document_fromstring(markup)
    except (ValueError, lxml.etree.LxmlError):
        return []
    base = url
    for element in root.iter("base"):
        href = element.get("href")
        if href is not None and href.strip():
            try:
                base = urljoin(url, href.strip())
            except ValueError:
                base = url
            break
    pairs = ((a.get("href"), a.text_content()) for a in root.iter("a") if a.get("href") is not None)
    return _clean_links(pairs, base)


def _row(
    *,
    url: str,
    timestamp: str,
    digest: str | None,
    title: str | None,
    lang: str | None,
    dateline: str | None,
    outlinks: list[dict[str, Any]],
    input_name: str,
    input_offset: int,
) -> dict[str, Any]:
    return {
        "url": url,
        "urlkey_guess": _urlkey(url),
        "timestamp": timestamp,
        "digest": digest,
        "title": title,
        "lang": lang,
        "dateline": dateline,
        "date_basis": models.date_basis_for(dateline, timestamp),
        "outlinks": outlinks,
        "input_name": input_name,
        "input_offset": input_offset,
        "extractor_version": EXTRACTOR_VERSION,
    }


def _warc_row(
    record: Any, name: str, offset_of: Callable[[], int], skipped: Counter[str]
) -> dict[str, Any] | None:
    """The row of one WARC or ARC record, or None (counted in ``skipped``).

    ``offset_of`` is called only after the payload is read, because warcio reads
    a record to its end to report its offset.
    """
    if record.rec_type != "response":
        skipped["not_response"] += 1
        return None
    http = record.http_headers
    if http is None or not _is_2xx(http.get_statuscode()):
        skipped["not_2xx"] += 1
        return None
    content_type = http.get_header("Content-Type")
    if _media_type(content_type) not in _HTML_TYPES:
        skipped["not_html"] += 1
        return None
    payload = _read_limited(record.content_stream(), MAX_PAYLOAD_BYTES)
    if payload is None:
        skipped["too_large"] += 1
        return None
    offset = int(offset_of())
    url = _target_uri(record.rec_headers.get_header("WARC-Target-URI"))
    timestamp = util.to_ts14(record.rec_headers.get_header("WARC-Date") or "")
    if not url or timestamp is None:
        skipped["unreadable"] += 1
        return None
    digest = _payload_digest(record.rec_headers.get_header("WARC-Payload-Digest"))
    html = extract.decode_html(payload, content_type)
    page = extract.extract(html, url, capture_ts=timestamp)
    return _row(
        url=url,
        timestamp=timestamp,
        digest=digest or util.sha1_b32(payload),
        title=page.title,
        lang=page.lang,
        dateline=page.dateline,
        outlinks=_html_outlinks(html, url),
        input_name=name,
        input_offset=offset,
    )


def _get(value: object, *keys: str) -> Any:
    """``value[k1][k2]...`` through dicts only; None as soon as a step is missing."""
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _wat_row(
    record: Any, name: str, offset_of: Callable[[], int], skipped: Counter[str]
) -> dict[str, Any] | None:
    """The row of one WAT metadata record, or None (counted in ``skipped``)."""
    if record.rec_type != "metadata":
        skipped["not_response"] += 1
        return None
    payload = _read_limited(record.content_stream(), MAX_PAYLOAD_BYTES)
    if payload is None:
        skipped["too_large"] += 1
        return None
    offset = int(offset_of())
    document = json.loads(payload.decode("utf-8"))
    envelope = _get(document, "Envelope")
    header = _get(envelope, "WARC-Header-Metadata")
    # [M] the key paths of the record type, the status, the title, the base and the links.
    if _get(header, "WARC-Type") != "response":
        skipped["not_response"] += 1
        return None
    response = _get(envelope, "Payload-Metadata", "HTTP-Response-Metadata")
    if not _is_2xx(_get(response, "Response-Message", "Status")):
        skipped["not_2xx"] += 1
        return None
    meta = _get(response, "HTML-Metadata")
    if not isinstance(meta, dict):
        # A WAT holds HTML-Metadata for HTML responses only.
        skipped["not_html"] += 1
        return None
    url = _target_uri(_get(header, "WARC-Target-URI"))
    date = _get(header, "WARC-Date")
    timestamp = util.to_ts14(date) if isinstance(date, str) else None
    if not url or timestamp is None:
        skipped["unreadable"] += 1
        return None
    found = _get(meta, "Head", "Title")
    title = " ".join(found.split())[:_MAX_TITLE_CHARS] if isinstance(found, str) else ""
    base = url
    declared = _get(meta, "Head", "Base")
    if isinstance(declared, str) and declared.strip():
        try:
            base = urljoin(url, declared.strip())
        except ValueError:
            base = url
    links = _get(meta, "Links")
    pairs = (
        (link.get("url"), link.get("text"))
        for link in (links if isinstance(links, list) else [])
        if isinstance(link, dict) and link.get("path") == "A@/href"
    )
    return _row(
        url=url,
        timestamp=timestamp,
        digest=_payload_digest(_get(header, "WARC-Payload-Digest")),
        title=title or None,
        lang=None,
        dateline=None,
        outlinks=_clean_links(pairs, base),
        input_name=name,
        input_offset=offset,
    )


def _iter_rows(path: Path, kind: str, skipped: Counter[str]) -> Iterator[dict[str, Any]]:
    """Rows of one input in file order; skipped records are counted in ``skipped``."""
    read_row = _wat_row if kind == "wat" else _warc_row
    with open(path, "rb") as handle:
        iterator = ArchiveIterator(handle, arc2warc=kind == "arc")
        records = iter(iterator)
        while True:
            try:
                record = next(records)
            except StopIteration:
                return
            except _RECORD_ERRORS:
                # The stream cannot be followed past a broken record; what came before is kept.
                skipped["unreadable"] += 1
                return
            try:
                row = read_row(record, path.name, iterator.get_record_offset, skipped)
            except _RECORD_ERRORS:
                skipped["unreadable"] += 1
                continue
            if row is not None:
                yield row


def extract_file(path: str | os.PathLike[str]) -> Iterator[dict[str, Any]]:
    """The rows of one local WARC, ARC or WAT file, lazily, in file order.

    Each row has exactly the ``ROW_COLUMNS`` keys and never the page's text.

    WARC and ARC: only response records (every ARC record but the file header)
    with a 2xx HTTP status, a Content-Type of text/html or
    application/xhtml+xml and a payload of at most ``MAX_PAYLOAD_BYTES``. url is
    the WARC-Target-URI, timestamp the WARC-Date as 14 digits, digest the
    WARC-Payload-Digest without ``sha1:`` (or the base32 SHA-1 of the payload
    when the header is absent or names another algorithm). title, lang and
    dateline come from ``extract.extract``, date_basis from
    ``models.date_basis_for``. Outlinks come from a parse of their own: every
    ``a[@href]`` resolved against the ``<base href>`` (itself resolved against
    the URL) or the URL, kept when http(s), fragment removed, at most 2048
    characters, with its anchor text collapsed and cut to ``MAX_ANCHOR_CHARS``,
    in document order, at most ``MAX_OUTLINKS``.

    WAT: metadata records describing a 2xx response that has HTML metadata.
    url, timestamp and digest come from the WARC header metadata, the title
    from the HTML head, and the outlinks from the ``A@/href`` links under the
    same rules; lang and dateline are None.

    urlkey_guess and target_urlkey are ``surt.urlkey_guess``, or None when it
    refuses the URL. Raises ValueError at once for a remote path or a name that
    is not a WARC, ARC or WAT name; a missing file raises FileNotFoundError on
    the first read.
    """
    local = _local(path, "input")
    kind = input_kind(local)
    return _iter_rows(local, kind, Counter())


# ------------------------------------------------------------------ writing


def _write_json_document(path: Path, value: Any) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _sql_path(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _write_rows(rows: Iterable[dict[str, Any]], target: Path, flush_rows: int) -> int:
    """Write rows to ``target`` as Parquet (via JSONL and DuckDB), ordered by input_offset."""
    pid = os.getpid()
    tmp_json = target.with_name(f"{target.name}.tmp-{pid}.jsonl")
    tmp_parquet = target.with_name(f"{target.name}.tmp-{pid}")
    written = 0
    try:
        with open(tmp_json, "w", encoding="utf-8", newline="\n") as handle:
            buffer: list[str] = []
            for row in rows:
                buffer.append(
                    json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
                written += 1
                if len(buffer) >= flush_rows:
                    handle.writelines(buffer)
                    buffer.clear()
            handle.writelines(buffer)
        columns = ", ".join(f'"{name}"' for name in ROW_COLUMNS)
        types = "{" + ", ".join(f"'{name}': '{kind}'" for name, kind in _COLUMN_TYPES.items()) + "}"
        con = duckdb.connect(":memory:")
        try:
            con.execute("SET threads=1")
            con.execute(
                f"COPY (SELECT {columns} FROM read_json({_sql_path(tmp_json)}, "
                f"format='newline_delimited', columns={types}, hive_partitioning = false) "
                f"ORDER BY input_offset) "
                f"TO {_sql_path(tmp_parquet)} (FORMAT parquet, COMPRESSION zstd)"
            )
        finally:
            con.close()
        os.replace(tmp_parquet, target)
    finally:
        tmp_json.unlink(missing_ok=True)
        tmp_parquet.unlink(missing_ok=True)
    return written


# ------------------------------------------------------------------ the job


def _shard(shard: object) -> tuple[int, int]:
    if (
        not isinstance(shard, tuple)
        or len(shard) != 2
        or any(isinstance(part, bool) or not isinstance(part, int) for part in shard)
    ):
        raise ValueError(f"shard must be a pair of integers (i, n), not {shard!r}")
    index, count = shard
    if count < 1 or not 0 <= index < count:
        raise ValueError(f"shard (i, n) needs 0 <= i < n, not {shard!r}")
    return index, count


def run(
    inputs: Sequence[str | os.PathLike[str]],
    out_dir: str | os.PathLike[str],
    *,
    shard: tuple[int, int] = (0, 1),
    flush_rows: int = 100_000,
) -> dict[str, Any]:
    """Extract the inputs of one shard into ``out_dir``; returns the counts of this run.

    The inputs whose ``shard_of(basename, n) == i`` are taken, in the given
    order. An input whose ``out_dir/done/<sha1(basename)>.done`` marker exists
    is skipped. Every other one is written to
    ``out_dir/rows/<sha1(basename)[:16]>.parquet`` (ordered by input_offset,
    with ``flush_rows`` rows held in memory at most), and then its marker, a
    JSON document {"input", "rows", "skipped": {reason: n},
    "extractor_version"}, is written. Both files are written atomically.

    Returns {"selected", "done_before", "processed", "rows", "skipped":
    {reason: n}}, rows and skipped counted over the inputs processed now.
    Raises ValueError for a remote input or out_dir, an input name that is not
    a WARC, ARC or WAT name, two inputs with one basename, a bad shard,
    flush_rows below 1, or a selected input that is not a file.
    """
    if isinstance(inputs, (str, bytes, os.PathLike)) or not isinstance(inputs, Sequence):
        raise ValueError("inputs must be a list of paths")
    paths = [_local(value, "input") for value in inputs]
    out = _local(out_dir, "out_dir")
    index, count = _shard(shard)
    if isinstance(flush_rows, bool) or not isinstance(flush_rows, int) or flush_rows < 1:
        raise ValueError(f"flush_rows must be an integer of at least 1, not {flush_rows!r}")
    kinds = {path.name: input_kind(path) for path in paths}
    if len(kinds) != len(paths):
        names = [path.name for path in paths]
        repeated = sorted({name for name in names if names.count(name) > 1})
        raise ValueError(f"two inputs share a basename: {', '.join(repeated)}")

    selected = [path for path in paths if shard_of(path.name, count) == index]
    for path in selected:
        if not path.is_file():
            raise ValueError(f"input is not a file: {path.as_posix()}")

    rows_dir = out / "rows"
    done_dir = out / "done"
    totals: Counter[str] = Counter()
    result: dict[str, Any] = {
        "selected": len(selected),
        "done_before": 0,
        "processed": 0,
        "rows": 0,
    }
    for path in selected:
        digest = hashlib.sha1(path.name.encode("utf-8")).hexdigest()
        marker = done_dir / f"{digest}.done"
        if marker.exists():
            result["done_before"] += 1
            continue
        rows_dir.mkdir(parents=True, exist_ok=True)
        done_dir.mkdir(parents=True, exist_ok=True)
        skipped: Counter[str] = Counter()
        written = _write_rows(
            _iter_rows(path, kinds[path.name], skipped),
            rows_dir / f"{digest[:16]}.parquet",
            flush_rows,
        )
        counts = {reason: skipped[reason] for reason in SKIP_REASONS}
        _write_json_document(
            marker,
            {
                "input": path.name,
                "rows": written,
                "skipped": counts,
                "extractor_version": EXTRACTOR_VERSION,
            },
        )
        result["processed"] += 1
        result["rows"] += written
        totals.update(counts)
    result["skipped"] = {reason: totals[reason] for reason in SKIP_REASONS}
    return result


# ------------------------------------------------------------------ command line


def _read_list(path: Path) -> list[Path]:
    """The local paths of an inputs list; blank lines and ``#`` lines are ignored."""
    paths = []
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.strip()
            if text and not text.startswith("#"):
                paths.append(_local(text, "input"))
    return paths


def _parse_shard(text: str) -> tuple[int, int]:
    found = _SHARD_RE.fullmatch(text.strip())
    if not found:
        raise ValueError(f"--shard must be i/n, such as 0/4, not {text!r}")
    return int(found.group(1)), int(found.group(2))


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m pastsearch.topicindex.extract_job --inputs LIST --out DIR --shard i/n``.

    Prints run's result as a JSON document on stdout and returns 0. A
    ValueError or OSError (a remote path in LIST included) prints its message
    on stderr and returns 2, as does a usage error; ``--help`` returns 0.
    ``--shard`` defaults to 0/1, every input.
    """
    parser = argparse.ArgumentParser(
        prog="python -m pastsearch.topicindex.extract_job",
        description="Extract link and title facts (never text) from local WARC, ARC and WAT "
        "files, one shard at a time.",
    )
    parser.add_argument("--inputs", required=True, metavar="LIST", help="file of input paths")
    parser.add_argument("--out", required=True, metavar="DIR", help="output folder")
    parser.add_argument("--shard", default="0/1", metavar="i/n", help="this run's shard")
    try:
        options = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        listing = _local(options.inputs, "--inputs")
        result = run(_read_list(listing), options.out, shard=_parse_shard(options.shard))
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
