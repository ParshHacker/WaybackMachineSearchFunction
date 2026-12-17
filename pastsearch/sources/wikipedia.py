"""Wikipedia link facts as dated topic evidence: citations from article text, external links from SQL.

Two readers, both local only:

- ``ingest_citations`` reads article wikitext (JSON lines or an XML dump) and
  turns each dated citation template ({{cite web}}, {{cite news}},
  {{citation}}, ...) into a row: the cited URL was known by its access date
  (or archive date). Label kind "wiki_cite".
- ``ingest_links`` reads the externallinks SQL dump: the article linked the
  URL by the dump's day, or by a known first-seen day. Label kind
  "wiki_link" or "wiki_link_first_seen".

Rows carry link facts only: no article text, no title, no description.

It must never:

- read a held-out article: ``holdout_ids`` is required, with no default,
  because forgetting it would put gold answers into the index;
- open a remote input, or let an excluded URL or a URL with user info through;
- guess a date: an undated citation is skipped, and so is one dated after
  the revision or before 1991.
"""

from __future__ import annotations

import bz2
import gzip
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from pastsearch import util
from pastsearch.sources import _common
from pastsearch.sources._common import IngestReport, Writer, make_row, refuse_remote, sha256_file

__all__ = [
    "EXTRACTOR_VERSION_CITE",
    "EXTRACTOR_VERSION_LINKS",
    "LICENCE",
    "SOURCE_ID",
    "Article",
    "Citation",
    "ingest_citations",
    "ingest_links",
    "iter_articles",
    "iter_sql_rows",
    "load_page_titles",
    "parse_citations",
]

SOURCE_ID: str = "wikipedia"
LICENCE: str = "CC-BY-SA-4.0"
EXTRACTOR_VERSION_CITE: str = "pastsearch-wiki-cite/1"
EXTRACTOR_VERSION_LINKS: str = "pastsearch-wiki-links/1"

_EARLIEST_DAY = "1991-01-01"
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_BRACES_RE = re.compile(r"\{\{|\}\}")
_SPLIT_RE = re.compile(r"\{\{|\}\}|\[\[|\]\]|\|")
_WEB_TS_RE = re.compile(r"/web/([0-9]{14})(?![0-9])")
_TABLE_RE = re.compile(r"^[A-Za-z0-9_]+$")
_COLUMN_RE = re.compile(rb"^\s+`([^`]+)`")
_SQL_VALUE_RE = re.compile(
    rb"(?P<null>NULL)(?![A-Za-z0-9_])"
    rb"|(?P<num>-?[0-9]+(?:\.[0-9]*)?(?:[eE][-+]?[0-9]+)?)"
    rb"|'(?P<str>(?:[^'\\]+|\\.|'')*)'",
    re.DOTALL | re.IGNORECASE,
)
_SQL_ESCAPE_RE = re.compile(rb"\\(.)|''", re.DOTALL)
_SQL_ESCAPES = {
    b"0": b"\x00",
    b"'": b"'",
    b'"': b'"',
    b"b": b"\x08",
    b"n": b"\n",
    b"r": b"\r",
    b"t": b"\t",
    b"Z": b"\x1a",
    b"\\": b"\\",
}
_DOMAIN_INDEX_RE = re.compile(
    r"^(?:(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*):)?//(?P<host>[^/:?#]*)(?::(?P<port>[0-9]+))?$"
)


@dataclass(frozen=True)
class Article:
    """One article: its wiki, page id, title (spaces, not underscores), revision and wikitext."""

    wiki: str
    page_id: int
    title: str
    revid: int | None
    timestamp: str | None
    wikitext: str


@dataclass(frozen=True)
class Citation:
    """One citation template occurrence: the cited URL, its day and the template name (lower case)."""

    url: str
    evidence_date: str
    template: str


# ------------------------------------------------------------------ wikitext


def _template_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of the inside of every {{...}} at any depth, in document order."""
    stack: list[int] = []
    spans: list[tuple[int, int]] = []
    for match in _BRACES_RE.finditer(text):
        if match.group() == "{{":
            stack.append(match.end())
        elif stack:
            spans.append((stack.pop(), match.start()))
    spans.sort()
    return spans


def _split_top(inner: str) -> list[str]:
    """Split at "|" outside nested {{ }} and [[ ]]."""
    parts: list[str] = []
    braces = brackets = 0
    last = 0
    for match in _SPLIT_RE.finditer(inner):
        token = match.group()
        if token == "{{":
            braces += 1
        elif token == "}}":
            braces = max(braces - 1, 0)
        elif token == "[[":
            brackets += 1
        elif token == "]]":
            brackets = max(brackets - 1, 0)
        elif braces == 0 and brackets == 0:
            parts.append(inner[last : match.start()])
            last = match.end()
    parts.append(inner[last:])
    return parts


def _is_http(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


def _first(params: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = params.get(name, "")
        if value:
            return value
    return ""


def _cite_url(params: Mapping[str, str]) -> str | None:
    url = params.get("url", "")
    if url:
        unwrapped = util.unwrap_archive_url(url)
        if _is_http(unwrapped):
            return unwrapped
    archive_url = _first(params, "archive-url", "archiveurl")
    if archive_url:
        unwrapped = util.unwrap_archive_url(archive_url)
        if unwrapped != archive_url and _is_http(unwrapped):
            return unwrapped
    return None


def _cite_day(params: Mapping[str, str]) -> str | None:
    for value in (
        _first(params, "access-date", "accessdate"),
        _first(params, "archive-date", "archivedate"),
    ):
        if value:
            iso = util.to_iso(value)
            if iso is not None:
                return iso[:10]
    match = _WEB_TS_RE.search(_first(params, "archive-url", "archiveurl"))
    if match is not None:
        iso = util.to_iso(match.group(1)[:8])
        if iso is not None:
            return iso[:10]
    return None


def parse_citations(
    wikitext: str, *, revision_day: str | None = None, counts: dict[str, int] | None = None
) -> list[Citation]:
    """Every dated citation template in ``wikitext``, one Citation per occurrence, in order.

    HTML comments are removed first. A template counts when its name (text
    before the first top-level "|", underscores as spaces, lower case) starts
    with "cite " or equals "citation"; nested templates count too. Named
    parameters are read (positional ones ignored, the last repeat wins).

    URL: ``url`` unwrapped from a replay link when that is http(s), else an
    ``archive-url`` (or ``archiveurl``) that unwraps to an http(s) address,
    else the occurrence is skipped as "bad_url". Day: the first of
    access-date (accessdate), then archive-date (archivedate) that
    util.parse_date reads, else the day of a 14-digit "/web/<ts>" in the
    archive URL, else "undated". A day after ``revision_day`` or before
    1991-01-01 is "bad_date". Skips are counted in ``counts`` when given.
    Raises ValueError when wikitext is not text or revision_day is not a real
    "YYYY-MM-DD" day.
    """
    if not isinstance(wikitext, str):
        raise ValueError("wikitext must be text")
    if revision_day is not None:
        _common._check_day(revision_day, "revision_day")
    text = _COMMENT_RE.sub("", wikitext)
    found: list[Citation] = []
    for start, end in _template_spans(text):
        parts = _split_top(text[start:end])
        name = " ".join(parts[0].replace("_", " ").split()).lower()
        if not (name.startswith("cite ") or name == "citation"):
            continue
        params: dict[str, str] = {}
        for part in parts[1:]:
            key, sep, value = part.partition("=")
            if sep:
                params[key.strip().lower()] = value.strip()
        url = _cite_url(params)
        if url is None:
            _common._bump(counts, "bad_url")
            continue
        day = _cite_day(params)
        if day is None:
            _common._bump(counts, "undated")
            continue
        if day < _EARLIEST_DAY or (revision_day is not None and day > revision_day):
            _common._bump(counts, "bad_date")
            continue
        found.append(Citation(url=url, evidence_date=day, template=name))
    return found


# ------------------------------------------------------------------ articles


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _jsonl_articles(path: str, wiki: str, counts: dict[str, int] | None) -> Iterator[Article]:
    opener: Callable[..., IO[str]] = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                _common._bump(counts, "malformed")
                continue
            if not isinstance(item, dict):
                _common._bump(counts, "malformed")
                continue
            page_id = item.get("page_id")
            title = item.get("title")
            wikitext = item.get("wikitext")
            line_wiki = item.get("wiki")
            line_wiki = wiki if line_wiki is None else line_wiki
            if (
                _int_or_none(page_id) is None
                or page_id < 0
                or not isinstance(title, str)
                or not title.replace("_", " ").strip()
                or not isinstance(wikitext, str)
                or not isinstance(line_wiki, str)
                or not _common._WIKI_RE.fullmatch(line_wiki)
            ):
                _common._bump(counts, "malformed")
                continue
            timestamp = item.get("timestamp")
            yield Article(
                wiki=line_wiki,
                page_id=page_id,
                title=title.replace("_", " ").strip(),
                revid=_int_or_none(item.get("revid")),
                timestamp=timestamp if isinstance(timestamp, str) else None,
                wikitext=wikitext,
            )


def _child_text(element: Any, path: str) -> str | None:
    found = element.find(path)
    return None if found is None else found.text


def _xml_articles(path: str, wiki: str, counts: dict[str, int] | None) -> Iterator[Article]:
    from lxml import etree

    lower = path.lower()
    if lower.endswith(".bz2"):
        stream: IO[bytes] = bz2.open(path, "rb")
    elif lower.endswith(".gz"):
        stream = gzip.open(path, "rb")
    else:
        stream = open(path, "rb")
    with stream:
        events = etree.iterparse(
            stream, events=("end",), tag="{*}page", resolve_entities=False, huge_tree=True
        )
        for _, page in events:
            article = _xml_article(page, wiki, counts)
            page.clear()
            while page.getprevious() is not None:
                del page.getparent()[0]
            if article is not None:
                yield article


def _xml_article(page: Any, wiki: str, counts: dict[str, int] | None) -> Article | None:
    if page.find("{*}redirect") is not None:
        _common._bump(counts, "redirect")
        return None
    ns_text = (_child_text(page, "{*}ns") or "").strip()
    if ns_text != "0":
        if ns_text.lstrip("-").isdigit():
            _common._bump(counts, "not_article")
        else:
            _common._bump(counts, "malformed")
        return None
    id_text = (_child_text(page, "{*}id") or "").strip()
    title = (_child_text(page, "{*}title") or "").replace("_", " ").strip()
    if not id_text.isdigit() or not title:
        _common._bump(counts, "malformed")
        return None
    revid_text = (_child_text(page, "{*}revision/{*}id") or "").strip()
    timestamp = _child_text(page, "{*}revision/{*}timestamp")
    return Article(
        wiki=wiki,
        page_id=int(id_text),
        title=title,
        revid=int(revid_text) if revid_text.isdigit() else None,
        timestamp=timestamp.strip() if timestamp else None,
        wikitext=_child_text(page, "{*}revision/{*}text") or "",
    )


def iter_articles(
    path: str | os.PathLike[str], *, wiki: str = "enwiki", counts: dict[str, int] | None = None
) -> Iterator[Article]:
    """Yield the articles of a local dump, one at a time.

    "*.jsonl" and "*.jsonl.gz" are JSON lines {"wiki", "page_id", "title",
    "revid", "timestamp", "wikitext"}, all in namespace 0; a line's own "wiki"
    wins over ``wiki``. A line without wikitext, an integer page_id or a
    title, or with a wiki not matching ^[a-z][a-z0-9_]*$, is "malformed".
    "*.xml", "*.xml.gz", "*.xml.bz2" and "*.bz2" are MediaWiki XML read with
    lxml iterparse: redirects ("redirect") and namespaces other than 0
    ("not_article") are skipped, and each page element is freed after use.
    Skips are counted in ``counts`` when given.

    Raises ValueError for a remote path, another file name, or a wiki that
    does not match ^[a-z][a-z0-9_]*$. Arguments are checked when this is
    called; the file is opened lazily.
    """
    refuse_remote(path)
    _common._check_wiki(wiki)
    name = os.fspath(path)
    lower = name.lower()
    if lower.endswith((".jsonl", ".jsonl.gz")):
        return _jsonl_articles(name, wiki, counts)
    if lower.endswith((".xml", ".xml.gz", ".xml.bz2", ".bz2")):
        return _xml_articles(name, wiki, counts)
    raise ValueError(f"unknown article dump type: {Path(name).name[:80]}")


def ingest_citations(
    path: str | os.PathLike[str],
    data_root: str | os.PathLike[str],
    *,
    holdout_ids: Collection[str],
    is_excluded: Callable[[str, object], bool],
    wiki: str = "enwiki",
    writer: Writer | None = None,
    input_sha256: str | None = None,
) -> IngestReport:
    """Turn the dated citations of a local article dump into evidence rows, in one writer call.

    An article whose "<wiki>:<page_id>" is in ``holdout_ids`` is skipped
    whole, before its text is parsed, and counted once as "holdout". Other
    articles' citations (``parse_citations``, bounded by the revision day)
    are counted per (url, day) and emitted sorted by (url, day), with label
    the article title, label kind "wiki_cite", basis "citation", source_item
    "<wiki>:<page_id>" and no title or description. ``is_excluded(url,
    None)`` True counts as "excluded".

    holdout_ids is required (TypeError when left out); an empty collection
    must be passed on purpose. A bare str, or an id not matching
    ^[a-z][a-z0-9_]*:[0-9]+$, raises ValueError, as do a remote path, an
    unknown dump type, a bad wiki, a non-callable is_excluded or writer, and
    a malformed input_sha256.
    """
    refuse_remote(path)
    held = _common._holdout_set(holdout_ids)
    _common._check_callable(is_excluded, "is_excluded")
    if writer is not None:
        _common._check_callable(writer, "writer")
    _common._check_sha(input_sha256)
    root = Path(data_root)
    report = IngestReport(
        source_id=SOURCE_ID,
        input_name=Path(os.fspath(path)).name,
        input_sha256="",
        extractor_version=EXTRACTOR_VERSION_CITE,
    )
    articles = iter_articles(path, wiki=wiki, counts=report.skipped)
    sha = input_sha256 or sha256_file(path)
    report.input_sha256 = sha

    def candidates() -> Iterator[dict[str, Any] | None]:
        for article in articles:
            item = f"{article.wiki}:{article.page_id}"
            if item in held:
                _common._bump(report.skipped, "holdout")
                continue
            iso = util.to_iso(article.timestamp) if article.timestamp else None
            cites = parse_citations(
                article.wikitext,
                revision_day=None if iso is None else iso[:10],
                counts=report.skipped,
            )
            tally = Counter((cite.url, cite.evidence_date) for cite in cites)
            for url, day in sorted(tally):
                yield make_row(
                    url=url,
                    evidence_date=day,
                    evidence_basis="citation",
                    label=article.title,
                    label_kind="wiki_cite",
                    count=tally[(url, day)],
                    title=None,
                    description=None,
                    source_id=SOURCE_ID,
                    source_item=item,
                    licence=LICENCE,
                    input_sha256=sha,
                    extractor_version=EXTRACTOR_VERSION_CITE,
                )

    chosen = writer or _common.default_writer
    files = chosen(_common._accepted(candidates(), report, is_excluded), root, SOURCE_ID, sha)
    report.files = list(files)
    return report


# ------------------------------------------------------------------ SQL dumps


def _sql_unescape(match: re.Match[bytes]) -> bytes:
    char = match.group(1)
    if char is None:
        return b"'"
    return _SQL_ESCAPES.get(char, char)


def _sql_tuples(line: bytes, start: int, number: int) -> Iterator[list[Any]]:
    """Parse "(v, ...),(v, ...);" from ``start``; ValueError naming the line on any fault."""
    end = len(line.rstrip())
    pos = start

    def fail() -> ValueError:
        return ValueError(f"malformed SQL tuple on line {number} at byte {pos}")

    while True:
        while pos < end and line[pos : pos + 1].isspace():
            pos += 1
        if line[pos : pos + 1] != b"(":
            raise fail()
        pos += 1
        values: list[Any] = []
        while True:
            while pos < end and line[pos : pos + 1].isspace():
                pos += 1
            match = _SQL_VALUE_RE.match(line, pos, end)
            if match is None:
                raise fail()
            if match["null"] is not None:
                values.append(None)
            elif match["num"] is not None:
                raw = match["num"]
                values.append(float(raw) if b"." in raw or b"e" in raw.lower() else int(raw))
            else:
                text = _SQL_ESCAPE_RE.sub(_sql_unescape, match["str"])
                values.append(text.decode("utf-8", errors="replace"))
            pos = match.end()
            while pos < end and line[pos : pos + 1].isspace():
                pos += 1
            sep = line[pos : pos + 1]
            pos += 1
            if sep == b",":
                continue
            if sep == b")":
                break
            raise fail()
        yield values
        while pos < end and line[pos : pos + 1].isspace():
            pos += 1
        sep = line[pos : pos + 1]
        if sep == b",":
            pos += 1
            continue
        if sep == b";" or pos >= end:
            return
        raise fail()


def _sql_rows(path: str, table: str) -> Iterator[dict[str, Any]]:
    create = f"CREATE TABLE `{table}`".encode()
    insert = f"INSERT INTO `{table}` VALUES ".encode()
    columns: list[str] | None = None
    in_create = False
    opener: Callable[..., IO[bytes]] = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rb") as handle:
        for number, line in enumerate(handle, start=1):
            if in_create:
                if line.startswith(b")"):
                    in_create = False
                    continue
                column = _COLUMN_RE.match(line)
                if column is not None and columns is not None:
                    columns.append(column.group(1).decode("utf-8", errors="replace"))
                continue
            if line.startswith(create) and line[len(create) : len(create) + 1] in (b" ", b"("):
                columns = []
                in_create = True
                continue
            if line.startswith(insert):
                if not columns:
                    raise ValueError(f"INSERT before CREATE TABLE `{table}` on line {number}")
                for values in _sql_tuples(line, len(insert), number):
                    if len(values) != len(columns):
                        raise ValueError(
                            f"malformed SQL tuple on line {number}: {len(values)} values "
                            f"for {len(columns)} columns"
                        )
                    yield dict(zip(columns, values, strict=True))


def iter_sql_rows(path: str | os.PathLike[str], table: str) -> Iterator[dict[str, Any]]:
    """Yield one dict per row of ``table`` in a local MediaWiki SQL dump (.sql or .sql.gz).

    Column names come from the CREATE TABLE block (each line starting with
    whitespace and a back-quoted name, up to the line starting with ")").
    Each "INSERT INTO `table` VALUES " line is split into tuples: NULL is
    None, numbers are int (float with "." or "e"), and quoted strings undo
    the MySQL escapes and are decoded as UTF-8 with errors="replace".

    Raises ValueError for a remote path, a table name that is not
    [A-Za-z0-9_]+, and (while iterating) a malformed tuple or an INSERT
    before its CREATE TABLE, naming the line number. Read line by line.
    """
    refuse_remote(path)
    if not isinstance(table, str) or not _TABLE_RE.fullmatch(table):
        raise ValueError(f"table must match [A-Za-z0-9_]+, got {table!r}")
    return _sql_rows(os.fspath(path), table)


def load_page_titles(page_sql_path: str | os.PathLike[str], namespace: int = 0) -> dict[int, str]:
    """{page_id: title with "_" as " "} for the rows of table "page" in ``namespace``.

    Rows whose page_id is not a whole number or whose title is not text are
    left out. Raises ValueError for a remote path or a namespace that is not
    an int, and as ``iter_sql_rows`` does.
    """
    if isinstance(namespace, bool) or not isinstance(namespace, int):
        raise ValueError("namespace must be an int")
    titles: dict[int, str] = {}
    for row in iter_sql_rows(page_sql_path, "page"):
        if row.get("page_namespace") != namespace:
            continue
        page_id = _int_or_none(row.get("page_id"))
        title = row.get("page_title")
        if page_id is None or not isinstance(title, str):
            continue
        titles[page_id] = title.replace("_", " ")
    return titles


def _rebuild_url(domain_index: object, path: object) -> str | None:
    """The URL of a newer-schema externallinks row, or None when it cannot be rebuilt.

    [M] el_to_domain_index is "<scheme>://<reversed host labels>." with an
    optional ":<port>"; "//" (protocol-relative) is read as "https:".
    """
    if not isinstance(domain_index, str):
        return None
    match = _DOMAIN_INDEX_RE.match(domain_index.strip())
    if match is None:
        return None
    labels = match["host"].removesuffix(".")
    if not labels:
        return None
    host = ".".join(reversed(labels.split(".")))
    scheme = (match["scheme"] or "https").lower()
    port = f":{match['port']}" if match["port"] else ""
    tail = path if isinstance(path, str) else ""
    return f"{scheme}://{host}{port}{tail}"


def ingest_links(
    dump_path: str | os.PathLike[str],
    data_root: str | os.PathLike[str],
    *,
    page_titles: Mapping[int, str],
    dump_date: str,
    is_excluded: Callable[[str, object], bool],
    holdout_ids: Collection[str],
    first_seen: Mapping[tuple[int, str], str] | None = None,
    wiki: str = "enwiki",
    writer: Writer | None = None,
    input_sha256: str | None = None,
) -> IngestReport:
    """Turn a local externallinks SQL dump into evidence rows, in one writer call.

    page_id is el_from. A row whose "<wiki>:<page_id>" is held out is skipped
    first ("holdout", one per row); a page_id not in ``page_titles`` is
    "not_article". The URL is el_to (older schema) or is rebuilt from
    el_to_domain_index and el_to_path. With ``first_seen[(page_id, url)]``
    the row's day is that day and its label kind "wiki_link_first_seen";
    otherwise the day is ``dump_date`` and the kind "wiki_link". Count 1,
    basis "citation", label the page title, source_item "<wiki>:<page_id>".
    ``is_excluded(url, None)`` True counts as "excluded".

    holdout_ids is required (TypeError when left out). Raises ValueError for
    a remote path, a dump_date that is not a real "YYYY-MM-DD" day, a bare
    str or malformed holdout id, a bad wiki, page_titles or first_seen that
    are not mappings, a non-callable is_excluded or writer, a malformed
    input_sha256, and (while the writer reads) a first_seen day that is not
    a real day or a malformed SQL tuple.
    """
    refuse_remote(dump_path)
    held = _common._holdout_set(holdout_ids)
    day_default = _common._check_day(dump_date, "dump_date")
    _common._check_wiki(wiki)
    if not isinstance(page_titles, Mapping):
        raise ValueError("page_titles must be a mapping of page_id to title")
    if first_seen is not None and not isinstance(first_seen, Mapping):
        raise ValueError("first_seen must be a mapping of (page_id, url) to a day, or None")
    _common._check_callable(is_excluded, "is_excluded")
    if writer is not None:
        _common._check_callable(writer, "writer")
    _common._check_sha(input_sha256)
    root = Path(data_root)
    report = IngestReport(
        source_id=SOURCE_ID,
        input_name=Path(os.fspath(dump_path)).name,
        input_sha256="",
        extractor_version=EXTRACTOR_VERSION_LINKS,
    )
    rows = iter_sql_rows(dump_path, "externallinks")
    sha = input_sha256 or sha256_file(dump_path)
    report.input_sha256 = sha

    def candidates() -> Iterator[dict[str, Any] | None]:
        for row in rows:
            page_id = _int_or_none(row.get("el_from"))
            if page_id is None:
                _common._bump(report.skipped, "malformed")
                continue
            item = f"{wiki}:{page_id}"
            if item in held:
                _common._bump(report.skipped, "holdout")
                continue
            label = page_titles.get(page_id)
            if not isinstance(label, str) or not label.strip():
                _common._bump(report.skipped, "not_article")
                continue
            if "el_to" in row:
                url = row["el_to"] if isinstance(row["el_to"], str) else None
            else:
                url = _rebuild_url(row.get("el_to_domain_index"), row.get("el_to_path"))
            if url is None:
                yield None
                continue
            seen_day = None if first_seen is None else first_seen.get((page_id, url))
            yield make_row(
                url=url,
                evidence_date=day_default if seen_day is None else seen_day,
                evidence_basis="citation",
                label=label,
                label_kind="wiki_link" if seen_day is None else "wiki_link_first_seen",
                count=1,
                title=None,
                description=None,
                source_id=SOURCE_ID,
                source_item=item,
                licence=LICENCE,
                input_sha256=sha,
                extractor_version=EXTRACTOR_VERSION_LINKS,
            )

    chosen = writer or _common.default_writer
    files = chosen(_common._accepted(candidates(), report, is_excluded), root, SOURCE_ID, sha)
    report.files = list(files)
    return report
