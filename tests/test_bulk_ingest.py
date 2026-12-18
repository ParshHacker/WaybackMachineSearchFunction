"""Tests for bulk_ingest: the operator's WARC and ARC folders indexed in place (contract section 10).

Every WARC file is built in the test under tmp_path with warcio's writer, as
tests/fixtures/make_tiny_warc.py does; ARC files are written by hand in the
classic ARC v1 layout, and one ARC fixture (tests/fixtures/bulk_sample.arc.gz,
copied from the staging fixtures) is read as it is. All pages are invented, on
example.com, example.org and example.net. The App's transport fails on any
request, and no test makes one.
"""

from __future__ import annotations

import gzip
import os
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch import bulk_ingest
from pastsearch.app import App
from pastsearch.bulk_ingest import (
    BULK_SOURCES,
    HTML_TYPES,
    WARC_SUFFIXES,
    InputNotDeclared,
    done_key,
    ingest_warc,
    is_common_crawl_warcinfo,
)
from pastsearch.config import Config
from pastsearch.util import sha1_b32
from tests.helpers import FakeClock, FakeServer, Responder

FIXTURES = Path(__file__).parent / "fixtures"
ARC_FIXTURE = FIXTURES / "bulk_sample.arc.gz"
ARC_FIXTURE_URL = "http://kites.example.net/"

DECLARE: dict[str, str] = {
    "source_id": "bulk",
    "licence": "CC0-1.0",
    "licence_evidence": "the collection's README",
}
REPORT_KEYS = [
    "input_id",
    "root_id",
    "source_id",
    "files_seen",
    "files_done",
    "files_skipped",
    "records",
    "pages_added",
    "pages_existing",
    "excluded",
    "not_html",
    "bad_records",
    "errors",
]
READ_FAILED = "the file could not be read to the end"


# ------------------------------------------------------------------ files


@dataclass(frozen=True)
class Rec:
    """One record to write: a ``response`` unless ``kind`` says otherwise."""

    url: str
    body: bytes
    when: str | None = "2009-05-03T10:20:30Z"  # WARC-Date; None writes none
    status: str = "200 OK"
    ctype: str | None = "text/html"
    kind: str = "response"


def html(title: str, words: str = "") -> bytes:
    """A small page whose bytes differ for every title (the store de-duplicates by digest)."""
    text = words or f"A page about {title}, written long ago and kept by a crawler."
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><h1>{title}</h1><p>{text}</p></body></html>"
    ).encode()


def _record(writer: WARCWriter, rec: Rec) -> Any:
    headers = {"WARC-Date": rec.when or "2001-01-01T00:00:00Z"}
    if rec.kind == "response":
        fields = [("Content-Type", rec.ctype)] if rec.ctype else []
        record = writer.create_warc_record(
            rec.url,
            "response",
            payload=BytesIO(rec.body),
            length=len(rec.body),
            http_headers=StatusAndHeaders(rec.status, fields, protocol="HTTP/1.1"),
            warc_headers_dict=headers,
        )
    else:
        record = writer.create_warc_record(
            rec.url,
            rec.kind,
            payload=BytesIO(rec.body),
            length=len(rec.body),
            warc_content_type=rec.ctype or "application/octet-stream",
            warc_headers_dict=headers,
        )
    if rec.when is None:
        record.rec_headers.remove_header("WARC-Date")
    return record


def write_warc(
    path: Path, recs: list[Rec], *, info: dict[str, str] | None = None, compress: bool = True
) -> list[int]:
    """A WARC file (one gzip member per record unless ``compress`` is False); the record offsets.

    ``info`` writes a ``warcinfo`` record with those fields first.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    offsets: list[int] = []
    with open(path, "wb") as handle:
        writer = WARCWriter(handle, gzip=compress)
        if info is not None:
            record = writer.create_warcinfo_record(path.name, info)
            record.rec_headers.replace_header("WARC-Date", "2026-01-01T00:00:00Z")
            writer.write_record(record)
        for rec in recs:
            offsets.append(handle.tell())
            writer.write_record(_record(writer, rec))
    return offsets


def write_arc(path: Path, recs: list[tuple[str, str, bytes]], *, desc_lines: bytes = b"") -> None:
    """A classic ARC v1 file, gzipped per record, of ``(url, 14-digit date, body)``.

    ``desc_lines`` go into the ``filedesc://`` record that opens every ARC file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    desc = (
        b"1 0 Example\n" + desc_lines + b"URL IP-address Archive-date Content-type Archive-length\n"
    )
    head = f"filedesc://{path.name} 0.0.0.0 20010101000000 text/plain {len(desc)}\n".encode()
    with open(path, "wb") as handle:
        handle.write(gzip.compress(head + desc + b"\n", mtime=0))
        for url, date14, body in recs:
            payload = b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n" + body
            line = f"{url} 192.0.2.1 {date14} text/html {len(payload)}\n".encode()
            handle.write(gzip.compress(line + payload + b"\n", mtime=0))


# --------------------------------------------------------------- fixtures


def refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"bulk ingest sent a request to {request.url.host}")


def make_app(
    cfg: Config, clock: FakeClock, respond: Responder | None = None
) -> tuple[App, FakeServer]:
    """The pattern of tests/test_app.py (contract 3.8), copied rather than imported."""
    server = FakeServer(clock, respond)
    app = App(cfg, httpx.MockTransport(server), clock=clock, sleep=clock.sleep, wall_clock=clock)
    return app, server


@pytest.fixture
def downloads(tmp_path: Path) -> Path:
    """The operator's download folder, listed in cfg.external_warc_roots."""
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


@pytest.fixture
def crawl(downloads: Path) -> Path:
    """The input's own folder, inside the configured root."""
    folder = downloads / "crawl"
    folder.mkdir()
    return folder


@pytest.fixture
def bulk_cfg(tmp_path: Path, downloads: Path) -> Config:
    return Config(
        archive_root=tmp_path / "archive",
        models_root=tmp_path / "models",
        external_warc_roots=[downloads],
    )


@pytest.fixture
def app_and_server(bulk_cfg: Config, clock: FakeClock) -> Iterator[tuple[App, FakeServer]]:
    app, server = make_app(bulk_cfg, clock, refuse)
    try:
        yield app, server
    finally:
        app.close()
    assert server.calls == 0, "bulk ingest made a network request"


@pytest.fixture
def app(app_and_server: tuple[App, FakeServer]) -> App:
    return app_and_server[0]


def run(app: App, root: Path, **kw: Any) -> dict[str, Any]:
    kw.setdefault("input_id", "crawl")
    return ingest_warc(app, root, **kw)


def located(app: App, body: bytes) -> dict[str, Any]:
    """What the store holds for the page with these bytes: page_info plus where its record is."""
    loc = app.store.locate(sha1_b32(body))
    assert loc is not None, "no stored page has these bytes"
    info = app.store.page_info(loc["id"])
    assert info is not None
    return {**info, "warc_path": loc["warc_path"], "warc_offset": loc["warc_offset"]}


def page_rows(app: App) -> int:
    return int(app.store.stats()["pages"])


def nothing_written(app: App, files: list[str]) -> bool:
    return (
        app.store.inputs.list() == []
        and app.store.warc_roots() == []
        and page_rows(app) == 0
        and all(app.store.meta_get(done_key("crawl", rel)) is None for rel in files)
    )


# ------------------------------------------------------------- constants


def test_the_public_constants_are_the_contracts() -> None:
    assert HTML_TYPES == ("text/html", "application/xhtml+xml")
    assert WARC_SUFFIXES == (".warc.gz", ".warc", ".arc.gz", ".arc")
    assert BULK_SOURCES == ("bulk", "commoncrawl")
    assert issubclass(InputNotDeclared, ValueError)
    assert done_key("crawl", "a/b.warc.gz") == "bulk_done:crawl:a/b.warc.gz"


# ---------------------------------------------------------- declaring


@pytest.mark.parametrize(
    "given",
    [{}, {"source_id": "bulk"}, {"licence": "CC0-1.0"}],
    ids=["neither", "source-only", "licence-only"],
)
def test_an_undeclared_input_is_refused_and_nothing_is_written(
    app: App, crawl: Path, given: dict[str, str]
) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    with pytest.raises(InputNotDeclared, match="declare the input first"):
        run(app, crawl, **given)
    assert nothing_written(app, ["a.warc.gz"])


def test_a_new_input_is_declared_with_its_folder_source_and_licence(app: App, crawl: Path) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    report = run(app, crawl, **DECLARE)
    declared = app.store.inputs.get("crawl")
    assert declared is not None
    assert declared["kind"] == "warc_root"
    assert declared["source_id"] == "bulk"
    assert declared["licence"] == "CC0-1.0"
    assert declared["licence_evidence"] == "the collection's README"
    assert declared["root_id"] == report["root_id"]
    roots = app.store.warc_roots()
    assert [root["id"] for root in roots] == [report["root_id"]]
    assert Path(roots[0]["path"]) == crawl
    assert report["input_id"] == "crawl" and report["source_id"] == "bulk"


def test_a_declared_input_runs_again_without_its_source_and_licence(app: App, crawl: Path) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    first = run(app, crawl, **DECLARE)
    again = run(app, crawl)
    same = run(app, crawl, source_id="bulk", licence="  CC0-1.0  ")
    assert again["root_id"] == same["root_id"] == first["root_id"]
    assert again["source_id"] == "bulk"
    assert len(app.store.warc_roots()) == 1


@pytest.mark.parametrize(
    ("given", "message"),
    [
        ({"licence": "CC-BY-4.0"}, "different licence"),
        ({"source_id": "commoncrawl"}, "different source id"),
    ],
)
def test_a_declared_input_refuses_another_licence_or_source(
    app: App, crawl: Path, given: dict[str, str], message: str
) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    run(app, crawl, **DECLARE)
    write_warc(crawl / "b.warc.gz", [Rec("http://www.example.com/b", html("b"))])
    with pytest.raises(ValueError, match=message):
        run(app, crawl, **given)
    assert app.store.meta_get(done_key("crawl", "b.warc.gz")) is None
    assert app.store.inputs.get("crawl")["licence"] == "CC0-1.0"  # type: ignore[index]


def test_a_declared_input_refuses_another_folder_and_registers_none(
    app: App, crawl: Path, downloads: Path
) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    run(app, crawl, **DECLARE)
    other = downloads / "other"
    write_warc(other / "b.warc.gz", [Rec("http://www.example.com/b", html("b"))])
    with pytest.raises(ValueError, match="that input is declared for another root"):
        run(app, other)
    with pytest.raises(ValueError, match="that input is declared for another root"):
        run(app, other, **DECLARE)
    assert len(app.store.warc_roots()) == 1
    assert app.store.locate(sha1_b32(html("b"))) is None


def test_a_new_input_needs_a_bulk_source_and_a_valid_id(app: App, crawl: Path) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    with pytest.raises(ValueError, match="source id"):
        run(app, crawl, source_id="wayback", licence="CC0-1.0")
    with pytest.raises(ValueError, match="input id"):
        run(app, crawl, input_id="Not An Id", source_id="bulk", licence="CC0-1.0")
    with pytest.raises(ValueError, match="licence"):
        run(app, crawl, source_id="bulk", licence="   ")
    assert nothing_written(app, ["a.warc.gz"])


def test_a_declared_input_of_another_kind_is_refused(app: App, crawl: Path) -> None:
    app.store.inputs.register("dump", kind="delicious", source_id="delicious", licence="unknown")
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    with pytest.raises(ValueError, match="not declared as a folder"):
        run(app, crawl, input_id="dump")
    assert page_rows(app) == 0


def test_the_root_must_be_an_existing_configured_folder(
    app: App, crawl: Path, tmp_path: Path
) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    with pytest.raises(ValueError, match="existing folder") as missing:
        run(app, crawl / "gone", **DECLARE)
    assert str(tmp_path) not in str(missing.value)
    with pytest.raises(ValueError, match="existing folder"):
        run(app, crawl / "a.warc.gz", **DECLARE)
    outside = tmp_path / "elsewhere"
    write_warc(outside / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    with pytest.raises(ValueError, match="external_warc_roots"):
        run(app, outside, **DECLARE)
    assert nothing_written(app, ["a.warc.gz"])


@pytest.mark.parametrize(
    "bad",
    [
        {"input_id": 7},
        {"source_id": 1},
        {"licence": b"CC0"},
        {"licence_evidence": None},
        {"progress": "print"},
    ],
)
def test_bad_arguments_raise_value_error(app: App, crawl: Path, bad: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {"input_id": "crawl", **DECLARE, **bad}
    with pytest.raises(ValueError):
        ingest_warc(app, crawl, **kwargs)
    with pytest.raises(ValueError):
        ingest_warc(app, 42, input_id="crawl", **DECLARE)  # type: ignore[arg-type]
    assert app.store.inputs.list() == []


# ------------------------------------------------------------- records


def test_only_html_200_responses_become_pages(app: App, crawl: Path) -> None:
    kept = [
        Rec("http://www.example.com/plain", html("plain")),
        Rec("http://www.example.com/xhtml", html("xhtml"), ctype="application/xhtml+xml"),
        Rec("http://www.example.com/utf8", html("utf8"), ctype="Text/HTML; charset=utf-8"),
    ]
    dropped = [
        Rec("http://www.example.com/missing", html("missing"), status="404 Not Found"),
        Rec("http://www.example.com/moved", html("moved"), status="301 Moved Permanently"),
        Rec("http://www.example.com/logo.png", b"\x89PNG not really", ctype="image/png"),
        Rec("http://www.example.com/notes.txt", b"plain text notes", ctype="text/plain"),
        Rec("http://www.example.com/untyped", html("untyped"), ctype=None),
    ]
    other_records = [
        Rec("http://www.example.com/resource", html("resource"), kind="resource"),
        Rec("http://www.example.com/meta", b"via: test", ctype="text/plain", kind="metadata"),
    ]
    write_warc(crawl / "a.warc.gz", kept + dropped + other_records)
    report = run(app, crawl, **DECLARE)
    assert report["records"] == len(kept) + len(dropped)  # response records only
    assert report["pages_added"] == len(kept)
    assert report["not_html"] == len(dropped)
    assert report["bad_records"] == report["excluded"] == report["pages_existing"] == 0
    for rec in kept:
        assert located(app, rec.body)["url"] == rec.url
    for rec in dropped + other_records:
        assert app.store.locate(sha1_b32(rec.body)) is None
    assert page_rows(app) == len(kept)


def test_records_without_a_usable_url_or_capture_time_are_bad_records(
    app: App, crawl: Path
) -> None:
    good = Rec("http://www.example.com/good", html("good"))
    bad = [
        Rec("http://www.example.com/undated", html("undated"), when=None),
        Rec("http://www.example.com/garbled", html("garbled"), when="sometime last spring"),
        Rec("http://:80/no-host.html", html("no host")),
    ]
    # warcio reads no HTTP headers for another scheme, so this one is not HTML at all.
    ftp = Rec("ftp://files.example.com/page.html", html("ftp"))
    write_warc(crawl / "a.warc.gz", [*bad, ftp, good])
    report = run(app, crawl, **DECLARE)
    assert report["bad_records"] == len(bad)
    assert report["not_html"] == 1
    assert report["pages_added"] == 1
    assert report["errors"] == []
    assert located(app, good.body)["url"] == good.url
    for rec in [*bad, ftp]:
        assert app.store.locate(sha1_b32(rec.body)) is None


def test_an_address_the_ledger_cannot_key_is_a_bad_record_and_the_run_goes_on(
    app: App, crawl: Path
) -> None:
    # A crawl can hold such addresses. The ledger refuses them with ValueError,
    # so they are never stored (fail closed), and they must not stop the run.
    unkeyable = [
        Rec("http://www.example.com:99999/big-port", html("big port")),
        Rec("http://www.example.com:abc/word-port", html("word port")),
    ]
    for rec in unkeyable:
        with pytest.raises(ValueError):
            app.exclusions.is_excluded(rec.url, rec.when)
    good = Rec("http://www.example.com/after", html("after"))
    write_warc(crawl / "a.warc.gz", [*unkeyable, good])
    write_warc(crawl / "b.warc.gz", [Rec("http://www.example.org/b", html("b"))])
    report = run(app, crawl, **DECLARE)
    assert report["bad_records"] == len(unkeyable)
    assert report["excluded"] == 0
    assert (report["files_done"], report["pages_added"], report["errors"]) == (2, 2, [])
    assert located(app, good.body)["url"] == good.url
    for rec in unkeyable:
        assert app.store.locate(sha1_b32(rec.body)) is None
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) is not None


def test_a_body_over_the_page_size_limit_is_not_stored(
    bulk_cfg: Config, clock: FakeClock, crawl: Path
) -> None:
    big = Rec("http://www.example.com/big", html("big", "word " * 400))
    small = Rec("http://www.example.com/small", html("small"))
    assert len(small.body) < 1000 < len(big.body)
    write_warc(crawl / "a.warc.gz", [big, small])
    app, server = make_app(replace(bulk_cfg, max_body_bytes=1000), clock, refuse)
    try:
        report = run(app, crawl, **DECLARE)
        assert report["bad_records"] == 1 and report["pages_added"] == 1
        assert app.store.locate(sha1_b32(big.body)) is None
        assert located(app, small.body)["url"] == small.url
    finally:
        app.close()
    assert server.calls == 0


def test_the_records_add_up(app: App, crawl: Path) -> None:
    app.exclusions.add("http://private.example.org/diary")
    write_warc(
        crawl / "a.warc.gz",
        [
            Rec("http://www.example.com/one", html("one")),
            Rec("http://www.example.com/one-again", html("one")),  # same bytes: a sighting
            Rec("http://www.example.com/png", b"png", ctype="image/png"),
            Rec("http://www.example.com/undated", html("undated"), when=None),
            Rec("http://private.example.org/diary", html("diary")),
        ],
    )
    report = run(app, crawl, **DECLARE)
    assert (report["pages_added"], report["pages_existing"]) == (1, 1)
    assert (report["not_html"], report["bad_records"], report["excluded"]) == (1, 1, 1)
    parts = ("pages_added", "pages_existing", "excluded", "not_html", "bad_records")
    assert report["records"] == sum(report[name] for name in parts) == 5


def test_the_report_has_exactly_the_contract_keys(app: App, crawl: Path) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])
    report = run(app, crawl, **DECLARE)
    assert list(report) == REPORT_KEYS
    assert report["files_seen"] == report["files_done"] == 1
    assert report["files_skipped"] == 0 and report["errors"] == []


# ------------------------------------------------------- stored pages


def test_every_stored_page_names_its_input_and_reads_back_from_the_operators_file(
    app: App, crawl: Path
) -> None:
    recs = {
        "a.warc.gz": [
            Rec("http://www.example.com/a1", html("a1")),
            Rec("http://www.example.com/a2", html("a2"), when="2010-02-01T00:00:00Z"),
        ],
        "sub/b.warc.gz": [Rec("https://blog.example.org/b1", html("b1"))],
    }
    offsets = {rel: write_warc(crawl / rel, items) for rel, items in recs.items()}
    before = {rel: (crawl / rel).read_bytes() for rel in recs}
    report = run(app, crawl, **DECLARE)
    assert report["pages_added"] == 3
    for rel, items in recs.items():
        for rec, offset in zip(items, offsets[rel], strict=True):
            row = located(app, rec.body)
            assert row["input_id"] == "crawl"
            assert row["has_record"] is True
            assert row["source"] == "bulk"
            assert row["capture_ts"] == rec.when
            assert row["warc_path"] == f"@{report['root_id']}/{rel}"
            assert row["warc_offset"] == offset
            record = app.store.read_warc_record(row["warc_path"], row["warc_offset"])
            assert record["body"] == rec.body
            assert record["warc_headers"]["WARC-Target-URI"] == rec.url
    # The operator's files are read, never written.
    assert {rel: (crawl / rel).read_bytes() for rel in recs} == before
    assert sorted(path.name for path in crawl.rglob("*") if path.is_file()) == [
        "a.warc.gz",
        "b.warc.gz",
    ]


def test_the_page_carries_its_title_dateline_and_date_basis(app: App, crawl: Path) -> None:
    body = (
        b'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        b"<title>Remembering the kite festival</title>"
        b'<meta name="date" content="2009-05-01"></head><body><div id="main">'
        b"<h1>Remembering the kite festival</h1><p>Posted on May 1, 2009</p>"
        b"<p>The kites over the harbour were red and gold this year, and the wind held "
        b"all afternoon. See <a href='http://www.example.org/kites'>the club page</a>.</p>"
        b"</div></body></html>"
    )
    rec = Rec("http://blog.example.com/2009/05/kites.html", body, when="2009-05-03T10:20:30Z")
    write_warc(crawl / "a.warc.gz", [rec])
    run(app, crawl, **DECLARE)
    row = located(app, body)
    page = app.store.get_page(row["id"])
    assert page is not None
    assert page.title == "Remembering the kite festival"
    assert page.dateline == "2009-05-01"
    assert page.date_basis == "dateline"
    assert page.digest == sha1_b32(body)
    assert "kites over the harbour" in app.store.get_text(row["id"])
    assert app.store.links_for(row["id"], "outlink") == ["http://www.example.org/kites"]


def test_the_charset_of_the_record_content_type_decodes_the_page(app: App, crawl: Path) -> None:
    body = (
        "<html><head><title>Le café du port</title></head><body>"
        "<p>Un café au coin de la rue, tous les matins avant le travail, depuis des années.</p>"
        "</body></html>"
    ).encode("iso-8859-1")
    rec = Rec("http://cafe.example.net/", body, ctype="text/html; charset=iso-8859-1")
    write_warc(crawl / "a.warc.gz", [rec])
    run(app, crawl, **DECLARE)
    row = located(app, body)
    page = app.store.get_page(row["id"])
    assert page is not None and page.title == "Le café du port"
    assert "Un café au coin" in app.store.get_text(row["id"])


def test_an_uncompressed_warc_is_read_and_its_records_read_back(app: App, crawl: Path) -> None:
    recs = [
        Rec("http://www.example.com/p1", html("p1")),
        Rec("http://www.example.com/p2", html("p2")),
    ]
    offsets = write_warc(crawl / "plain.warc", recs, info={"software": "test"}, compress=False)
    report = run(app, crawl, **DECLARE)
    assert report["pages_added"] == 2 and report["errors"] == []
    for rec, offset in zip(recs, offsets, strict=True):
        row = located(app, rec.body)
        assert row["warc_offset"] == offset
        assert app.store.read_warc_record(row["warc_path"], offset)["body"] == rec.body


# ------------------------------------------------------- Common Crawl


@pytest.mark.parametrize(
    "info",
    [
        {"isPartOf": "CC-MAIN-2009-2010", "software": "Nutch"},
        {"operator": "Common Crawl Foundation"},
        {"publisher": "The COMMON CRAWL project"},
    ],
    ids=["isPartOf", "operator", "publisher"],
)
def test_a_warcinfo_naming_common_crawl_gives_source_commoncrawl(
    app: App, crawl: Path, info: dict[str, str]
) -> None:
    cc = Rec("http://www.example.com/cc", html("cc"))
    own = Rec("http://www.example.com/own", html("own"))
    write_warc(crawl / "cc.warc.gz", [cc], info=info)
    write_warc(crawl / "own.warc.gz", [own])
    progress: list[dict[str, Any]] = []
    report = run(app, crawl, progress=progress.append, **DECLARE)
    assert report["source_id"] == "bulk"
    assert located(app, cc.body)["source"] == "commoncrawl"
    assert located(app, own.body)["source"] == "bulk"
    assert [(call["file"], call["source_id"]) for call in progress] == [
        ("cc.warc.gz", "commoncrawl"),
        ("own.warc.gz", "bulk"),
    ]


@pytest.mark.parametrize(
    "info",
    [
        {"isPartOf": "my-own-crawl-2009", "operator": "the operator"},
        {"software": "Heritrix", "description": "not a common-crawl.example.org mirror"},
    ],
)
def test_a_warcinfo_without_common_crawl_keeps_the_declared_source(
    app: App, crawl: Path, info: dict[str, str]
) -> None:
    rec = Rec("http://www.example.com/a", html("a"))
    write_warc(crawl / "a.warc.gz", [rec], info=info)
    run(app, crawl, **DECLARE)
    assert located(app, rec.body)["source"] == "bulk"


def test_an_input_declared_as_commoncrawl_gives_that_source_to_every_file(
    app: App, crawl: Path
) -> None:
    rec = Rec("http://www.example.com/a", html("a"))
    write_warc(crawl / "a.warc.gz", [rec])
    report = run(app, crawl, source_id="commoncrawl", licence="see the crawl's terms of use")
    assert report["source_id"] == "commoncrawl"
    assert located(app, rec.body)["source"] == "commoncrawl"


def test_only_a_warcinfo_before_the_first_page_decides_the_source(app: App, crawl: Path) -> None:
    first = Rec("http://www.example.com/first", html("first"))
    late_info = Rec(
        "urn:late-warcinfo",
        b"isPartOf: CC-MAIN-2009-2010\r\n",
        ctype="application/warc-fields",
        kind="warcinfo",
    )
    second = Rec("http://www.example.com/second", html("second"))
    write_warc(crawl / "a.warc.gz", [first, late_info, second])
    run(app, crawl, **DECLARE)
    assert located(app, first.body)["source"] == "bulk"
    assert located(app, second.body)["source"] == "bulk"


def test_is_common_crawl_warcinfo() -> None:
    assert is_common_crawl_warcinfo(b"software: Nutch\r\nisPartOf: CC-MAIN-2013-48\r\n")
    assert is_common_crawl_warcinfo("ISPARTOF : cc-main-2009-2010")
    assert is_common_crawl_warcinfo(b"operator: Common Crawl Admin\n")
    assert is_common_crawl_warcinfo(b"publisher: Common Crawl\n")
    assert not is_common_crawl_warcinfo(b"isPartOf: my-crawl\noperator: the operator\n")
    assert not is_common_crawl_warcinfo(b"description: a mirror of CC-MAIN-2009 data\n")
    assert not is_common_crawl_warcinfo(b"software: Common Crawl tools\n")  # not operator/publisher
    assert not is_common_crawl_warcinfo(b"")
    assert not is_common_crawl_warcinfo(b"\xff\xfe not text")


# ------------------------------------------------------------------ ARC


def test_an_arc_file_is_read_through_arc2warc(app: App, crawl: Path) -> None:
    shutil.copyfile(ARC_FIXTURE, crawl / "bulk_sample.arc.gz")
    report = run(app, crawl, **DECLARE)
    assert report["pages_added"] == 1 and report["errors"] == []
    loc = app.store.find_capture_id(ARC_FIXTURE_URL)
    assert loc is not None
    page_id, page = loc
    assert page.source == "bulk"
    assert page.capture_ts == "2009-06-15T12:00:00Z"
    assert page.title == "Kite Wiki (fixture)"
    info = app.store.page_info(page_id)
    assert info is not None and info["input_id"] == "crawl"
    stored = app.store.locate(page.digest)
    assert stored is not None
    record = app.store.read_warc_record(stored["warc_path"], stored["warc_offset"])
    assert b"Old kite page." in record["body"]


def test_an_arc_file_is_never_recognised_as_common_crawl(app: App, crawl: Path) -> None:
    body = html("arc page")
    write_arc(
        crawl / "old.arc.gz",
        [("http://www.example.net/arc", "20090101000000", body)],
        desc_lines=b"isPartOf: CC-MAIN-2009-2010\noperator: Common Crawl\npublisher: Common Crawl\n",
    )
    report = run(app, crawl, **DECLARE)
    assert report["pages_added"] == 1
    row = located(app, body)
    assert row["source"] == "bulk"
    assert row["capture_ts"] == "2009-01-01T00:00:00Z"


# ------------------------------------------------------------ exclusions


def test_an_excluded_record_is_skipped_at_its_own_capture_time(app: App, crawl: Path) -> None:
    app.exclusions.add("http://private.example.org/diary.html")
    app.exclusions.add("http://dated.example.net/", "2009", "2009")
    private = Rec("http://private.example.org/diary.html", html("diary"))
    dated_2009 = Rec("http://dated.example.net/", html("dated 2009"), when="2009-06-01T00:00:00Z")
    dated_2010 = Rec("http://dated.example.net/", html("dated 2010"), when="2010-06-01T00:00:00Z")
    public = Rec("http://www.example.com/public", html("public"))
    write_warc(crawl / "a.warc.gz", [private, dated_2009, dated_2010, public])
    report = run(app, crawl, **DECLARE)
    assert report["excluded"] == 2
    assert report["pages_added"] == 2
    assert app.store.locate(sha1_b32(private.body)) is None
    assert app.store.locate(sha1_b32(dated_2009.body)) is None
    assert located(app, dated_2010.body)["capture_ts"] == "2010-06-01T00:00:00Z"
    assert located(app, public.body)["url"] == public.url


def test_a_failing_exclusion_ledger_stops_the_run(
    app: App, crawl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_warc(crawl / "a.warc.gz", [Rec("http://www.example.com/a", html("a"))])

    def broken(url: str, ts: object = None) -> bool:
        raise RuntimeError("the exclusion ledger is missing entries")

    monkeypatch.setattr(app.exclusions, "is_excluded", broken)
    with pytest.raises(RuntimeError, match="ledger"):
        run(app, crawl, **DECLARE)
    assert page_rows(app) == 0
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) is None


# -------------------------------------------------------------- resuming


def three_files(crawl: Path) -> dict[str, list[Rec]]:
    files = {
        "a.warc.gz": [Rec(f"http://www.example.com/a{i}", html(f"a{i}")) for i in range(2)],
        "b.warc.gz": [Rec(f"http://www.example.com/b{i}", html(f"b{i}")) for i in range(3)],
        "c.warc.gz": [Rec(f"http://www.example.com/c{i}", html(f"c{i}")) for i in range(2)],
    }
    for rel, recs in files.items():
        write_warc(crawl / rel, recs)
    return files


def test_the_done_marker_records_the_file_and_its_counts(app: App, crawl: Path) -> None:
    write_warc(
        crawl / "a.warc.gz",
        [
            Rec("http://www.example.com/a", html("a")),
            Rec("http://www.example.com/img", b"gif", ctype="image/gif"),
        ],
    )
    run(app, crawl, **DECLARE)
    info = (crawl / "a.warc.gz").stat()
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) == {
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "records": 2,
        "pages": 1,
        "done_at": "2026-03-01T12:00:00Z",  # the app's wall clock (FakeClock)
    }


def test_a_second_run_skips_every_done_file(app: App, crawl: Path) -> None:
    three_files(crawl)
    first = run(app, crawl, **DECLARE)
    assert (first["files_done"], first["files_skipped"], first["pages_added"]) == (3, 0, 7)
    second = run(app, crawl)
    assert (second["files_seen"], second["files_done"], second["files_skipped"]) == (3, 0, 3)
    assert second["records"] == second["pages_added"] == second["pages_existing"] == 0
    assert page_rows(app) == 7


def test_a_touched_file_is_read_again_without_duplicate_pages(app: App, crawl: Path) -> None:
    files = three_files(crawl)
    run(app, crawl, **DECLARE)
    path = crawl / "b.warc.gz"
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    again = run(app, crawl)
    assert (again["files_done"], again["files_skipped"]) == (1, 2)
    assert again["pages_added"] == 0
    assert again["pages_existing"] == len(files["b.warc.gz"])
    assert page_rows(app) == 7
    marker = app.store.meta_get(done_key("crawl", "b.warc.gz"))
    assert isinstance(marker, dict) and marker["mtime_ns"] == path.stat().st_mtime_ns


class _Killed(BaseException):
    """A stand-in for the process being stopped (Ctrl-C, a kill) in the middle of a file."""


def test_an_interrupted_run_resumes_at_the_file_it_stopped_in(
    app: App, crawl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = three_files(crawl)
    real = app.store.add_indexed_page
    seen: list[str] = []

    def dies_in_file_b(page: Any, text: str, **kw: Any) -> tuple[int, bool]:
        if kw["rel_path"] == "b.warc.gz":
            seen.append(page.url)
            if len(seen) == 2:
                raise _Killed
        return real(page, text, **kw)

    monkeypatch.setattr(app.store, "add_indexed_page", dies_in_file_b)
    with pytest.raises(_Killed):
        run(app, crawl, **DECLARE)
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) is not None
    assert app.store.meta_get(done_key("crawl", "b.warc.gz")) is None
    assert page_rows(app) == 3  # all of a, and the first page of b

    monkeypatch.setattr(app.store, "add_indexed_page", real)
    resumed = run(app, crawl)
    assert (resumed["files_skipped"], resumed["files_done"]) == (1, 2)
    assert resumed["pages_existing"] == 1  # b's first page, stored before the stop
    assert resumed["pages_added"] == len(files["b.warc.gz"]) - 1 + len(files["c.warc.gz"])
    assert page_rows(app) == 7
    for rel in files:
        assert app.store.meta_get(done_key("crawl", rel)) is not None


# ---------------------------------------------------------- torn files


@pytest.mark.parametrize("cut", ["mid_file", "last_record_body"])
def test_a_torn_file_is_reported_and_the_next_file_is_still_done(
    app: App, crawl: Path, tmp_path: Path, cut: str
) -> None:
    files = three_files(crawl)
    torn = crawl / "b.warc.gz"
    whole = torn.read_bytes()
    keep = len(whole) // 2 if cut == "mid_file" else len(whole) - 40
    torn.write_bytes(whole[:keep])
    progress: list[dict[str, Any]] = []
    report = run(app, crawl, progress=progress.append, **DECLARE)
    assert report["errors"] == [{"file": "b.warc.gz", "error": f"EOFError: {READ_FAILED}"}]
    assert str(tmp_path) not in repr(report)
    assert report["files_done"] == 2
    assert app.store.meta_get(done_key("crawl", "b.warc.gz")) is None
    assert app.store.meta_get(done_key("crawl", "c.warc.gz")) is not None
    for rec in files["c.warc.gz"]:
        assert located(app, rec.body)["url"] == rec.url
    # The record the cut went through is never stored.
    assert app.store.locate(sha1_b32(files["b.warc.gz"][-1].body)) is None
    assert [call["status"] for call in progress] == ["done", "error", "done"]
    assert progress[1]["error"] == f"EOFError: {READ_FAILED}"

    # Once the file is whole again, the next run reads it; the others stay skipped.
    torn.write_bytes(whole)
    again = run(app, crawl)
    assert (again["files_done"], again["files_skipped"], again["errors"]) == (1, 2, [])
    assert page_rows(app) == 7


@pytest.mark.parametrize("damage", ["random_bytes", "flipped_bytes"])
def test_a_file_warcio_cannot_read_is_an_error(app: App, crawl: Path, damage: str) -> None:
    broken = crawl / "a.warc.gz"
    if damage == "random_bytes":
        broken.write_bytes(bytes(range(256)) * 8)
    else:
        write_warc(broken, [Rec(f"http://www.example.com/x{i}", html(f"x{i}")) for i in range(3)])
        data = bytearray(broken.read_bytes())
        for at in range(300, 330):  # inside the second record's gzip member
            data[at] ^= 0xFF
        broken.write_bytes(bytes(data))
    write_warc(crawl / "b.warc.gz", [Rec("http://www.example.com/b", html("b"))])
    report = run(app, crawl, **DECLARE)
    assert report["errors"] == [{"file": "a.warc.gz", "error": f"ArchiveLoadFailed: {READ_FAILED}"}]
    assert report["files_done"] == 1
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) is None
    assert app.store.meta_get(done_key("crawl", "b.warc.gz")) is not None


def test_a_page_the_store_refuses_is_one_files_error(
    app: App, crawl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_files(crawl)
    real = app.store.add_indexed_page

    def refuses_b(page: Any, text: str, **kw: Any) -> tuple[int, bool]:
        if kw["rel_path"] == "b.warc.gz":
            raise ValueError("a refusal that names /some/private/path")
        return real(page, text, **kw)

    monkeypatch.setattr(app.store, "add_indexed_page", refuses_b)
    report = run(app, crawl, **DECLARE)
    assert report["errors"] == [
        {"file": "b.warc.gz", "error": "ValueError: a page from the file could not be stored"}
    ]
    assert report["files_done"] == 2
    assert app.store.meta_get(done_key("crawl", "b.warc.gz")) is None


def test_a_failure_of_the_store_itself_stops_the_run(
    app: App, crawl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_files(crawl)

    def locked(page: Any, text: str, **kw: Any) -> tuple[int, bool]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app.store, "add_indexed_page", locked)
    with pytest.raises(sqlite3.OperationalError):
        run(app, crawl, **DECLARE)
    assert app.store.meta_get(done_key("crawl", "a.warc.gz")) is None


def test_a_page_extraction_fails_on_is_one_files_error(
    app: App, crawl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_files(crawl)
    real = bulk_ingest.extract

    def breaks_on_b1(markup: str, url: str, capture_ts: str | None = None) -> Any:
        if url.endswith("/b1"):
            raise RuntimeError("a parser bug")
        return real(markup, url, capture_ts)

    monkeypatch.setattr(bulk_ingest, "extract", breaks_on_b1)
    report = run(app, crawl, **DECLARE)
    assert report["errors"] == [
        {"file": "b.warc.gz", "error": "RuntimeError: a page in the file could not be extracted"}
    ]
    assert report["files_done"] == 2
    assert report["pages_added"] == 2 + 1 + 2  # b0 was stored before the failure


# ------------------------------------------------------- files and order


def test_files_are_found_below_the_root_by_suffix_in_sorted_order(app: App, crawl: Path) -> None:
    write_warc(crawl / "b" / "2.warc.gz", [Rec("http://www.example.com/b2", html("b2"))])
    write_warc(crawl / "z.warc.gz", [Rec("http://www.example.com/z", html("z"))])
    write_warc(crawl / "a.WARC.GZ", [Rec("http://www.example.com/a", html("a"))])
    write_warc(
        crawl / "b" / "1.warc", [Rec("http://www.example.com/b1", html("b1"))], compress=False
    )
    write_arc(crawl / "c" / "deep" / "old.ARC", [], desc_lines=b"")
    for name in ("notes.txt", "index.cdx", "partial.warc.gz.tmp", "warc.gz"):
        (crawl / name).write_text("not an archive")
    progress: list[dict[str, Any]] = []
    report = run(app, crawl, progress=progress.append, **DECLARE)
    # Sorted by the whole relative path: a file at the top can come after a sub-folder's.
    assert [call["file"] for call in progress] == [
        "a.WARC.GZ",
        "b/1.warc",
        "b/2.warc.gz",
        "c/deep/old.ARC",
        "z.warc.gz",
    ]
    assert report["files_seen"] == report["files_done"] == 5
    assert report["pages_added"] == 4
    assert report["errors"] == []


def test_progress_is_called_after_each_file_with_its_counts(app: App, crawl: Path) -> None:
    write_warc(
        crawl / "a.warc.gz",
        [
            Rec("http://www.example.com/a", html("a")),
            Rec("http://www.example.com/png", b"png", ctype="image/png"),
        ],
    )
    write_warc(crawl / "b.warc.gz", [Rec("http://www.example.com/b", html("b"))])
    calls: list[dict[str, Any]] = []
    run(app, crawl, progress=calls.append, **DECLARE)
    run(app, crawl, progress=calls.append)
    assert calls[0] == {
        "file": "a.warc.gz",
        "status": "done",
        "source_id": "bulk",
        "records": 2,
        "pages_added": 1,
        "pages_existing": 0,
        "excluded": 0,
        "not_html": 1,
        "bad_records": 0,
        "error": None,
    }
    assert [(call["file"], call["status"]) for call in calls] == [
        ("a.warc.gz", "done"),
        ("b.warc.gz", "done"),
        ("a.warc.gz", "skipped"),
        ("b.warc.gz", "skipped"),
    ]
    assert calls[2]["records"] == 0 and calls[2]["error"] is None


def test_an_empty_folder_gives_an_empty_report(app: App, crawl: Path) -> None:
    report = run(app, crawl, **DECLARE)
    assert report["files_seen"] == report["files_done"] == report["records"] == 0
    assert report["errors"] == []
    assert app.store.inputs.get("crawl") is not None


# ------------------------------------------------------------- network


class _NoNet:
    """Stands in for ``app.net``: any use of it fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"bulk ingest used app.net.{name}")


def test_no_request_is_made_and_app_net_is_never_touched(
    app_and_server: tuple[App, FakeServer], crawl: Path
) -> None:
    app, server = app_and_server
    three_files(crawl)
    shutil.copyfile(ARC_FIXTURE, crawl / "d.arc.gz")
    net = app.net
    app.net = _NoNet()  # type: ignore[assignment]
    try:
        report = run(app, crawl, **DECLARE)
    finally:
        app.net = net
    assert report["pages_added"] == 8 and report["errors"] == []
    assert server.calls == 0
