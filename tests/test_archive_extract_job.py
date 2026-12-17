"""Tests for pastsearch.topicindex.extract_job: link and title facts from WARC, ARC and WAT files.

Every input is built here, in tmp_path: WARC and WAT files with warcio's
WARCWriter, ARC files by hand (warcio reads ARC but does not write it). The
pages are invented and live on example.com, example.org and example.net.
Nothing touches the network.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import lxml.etree
import lxml.html
import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch import util
from pastsearch.topicindex import extract_job
from pastsearch.topicindex.extract_job import (
    EXTRACTOR_VERSION,
    MAX_ANCHOR_CHARS,
    MAX_OUTLINKS,
    MAX_PAYLOAD_BYTES,
    ROW_COLUMNS,
    SKIP_REASONS,
    extract_file,
    input_kind,
    main,
    run,
    shard_of,
)

# A sentence that stands only in the body text of the main page: outside the title and
# outside every link. It must never reach an output row or a done marker.
MARKER = "Zephyrine quillwort marmalade sentinel"

PAGE_URL = "http://example.com/kites/index.html"
PAGE = f"""<!DOCTYPE html>
<html lang="en"><head>
<title>Kites of the old web</title>
<meta property="article:published_time" content="2008-12-24">
<base href="http://example.com/docs/">
</head><body>
<h1>Kites</h1>
<p>{MARKER}. It is a long paragraph about kites, written for this test only, so that the
extractor has some text to read and nothing in it is a link.</p>
<ul>
<li><a href="guide.html#part2">Kite   guide
   for beginners</a></li>
<li><a href="http://example.org/other#top">Other site</a></li>
<li><a href="mailto:someone@example.com">Mail</a></li>
<li><a href="javascript:void(0)">Script</a></li>
<li><a href="ftp://example.net/file.txt">FTP</a></li>
<li><a href=" /root.html ">Root</a></li>
<li><a href="https://example.net/long?q={"x" * 2100}">Long</a></li>
<li><a name="no-href">No href</a></li>
<li><a href="#local">Local</a></li>
<li><a href="https://example.net/wide">{"w" * 300}</a></li>
</ul>
</body></html>
""".encode()

# It sorts before PAGE_URL but comes after it in the file: rows keep the file order.
XHTML_URL = "http://example.com/a.xhtml"
XHTML = b"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"
  "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>An XHTML page</title></head>
<body><p>Short.</p><p><a href="/next.xhtml">Next</a></p></body></html>
"""

EXPECTED_PAGE_LINKS = [
    ("http://example.com/docs/guide.html", "Kite guide for beginners"),
    ("http://example.org/other", "Other site"),
    ("http://example.com/root.html", "Root"),
    ("http://example.com/docs/", "Local"),
    ("https://example.net/wide", "w" * MAX_ANCHOR_CHARS),
]


def _http(status: str, content_type: str | None = "text/html; charset=utf-8") -> StatusAndHeaders:
    headers = [("Content-Type", content_type)] if content_type else []
    return StatusAndHeaders(status, headers, protocol="HTTP/1.1")


def _response(
    writer: WARCWriter,
    url: str,
    body: bytes,
    *,
    status: str = "200 OK",
    content_type: str | None = "text/html; charset=utf-8",
    date: str = "2009-05-01T12:00:00Z",
) -> None:
    record = writer.create_warc_record(
        url,
        "response",
        payload=io.BytesIO(body),
        http_headers=_http(status, content_type),
        warc_headers_dict={"WARC-Date": date},
    )
    writer.write_record(record)


class _NoPayloadDigestWriter(WARCWriter):
    """A WARCWriter that leaves WARC-Payload-Digest out, as some old crawlers did."""

    def ensure_digest(self, record: Any, block: bool = True, payload: bool = True) -> None:
        super().ensure_digest(record, block=block, payload=False)


def _write_main_warc(path: Path) -> dict[str, int]:
    """The main WARC fixture; returns {name: offset} of the records that give rows."""
    offsets: dict[str, int] = {}
    with open(path, "wb") as handle:
        writer = WARCWriter(handle, gzip=True)
        writer.write_record(writer.create_warcinfo_record(path.name, {"software": "test"}))
        offsets["page"] = handle.tell()
        _response(writer, PAGE_URL, PAGE)
        _response(
            writer, "http://example.com/missing", b"<html>gone</html>", status="404 Not Found"
        )
        _response(writer, "http://example.com/logo.png", b"\x89PNG....", content_type="image/png")
        writer.write_record(
            writer.create_revisit_record(
                PAGE_URL,
                digest="sha1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                refers_to_uri=PAGE_URL,
                refers_to_date="2009-05-01T12:00:00Z",
                http_headers=_http("200 OK"),
            )
        )
        big = b"<html><body><p>" + b"a" * MAX_PAYLOAD_BYTES + b"</p></body></html>"
        _response(writer, "http://example.com/huge.html", big)
        offsets["xhtml"] = handle.tell()
        _response(
            writer,
            XHTML_URL,
            XHTML,
            content_type="application/xhtml+xml",
            date="2010-02-03T04:05:06Z",
        )
        writer.write_record(
            writer.create_warc_record(
                PAGE_URL,
                "request",
                payload=io.BytesIO(b"GET /kites/index.html HTTP/1.1\r\nHost: example.com\r\n\r\n"),
                warc_content_type="application/http; msgtype=request",
            )
        )
    return offsets


def _arc_record(url: str, date14: str, content_type: str, block: bytes) -> bytes:
    return f"{url} 192.0.2.1 {date14} {content_type} {len(block)}\n".encode() + block + b"\n"


def _write_arc(path: Path, *, packed: bool) -> tuple[bytes, int]:
    """An ARC file (version 1) with its header, one HTML page and one 404; returns (body, offset)."""
    desc = b"1 0 Example Archive\nURL IP-address Archive-date Content-type Archive-length\n"
    body = (
        b"<html><head><title>An ARC page</title></head><body><a href='b.html'>B</a></body></html>"
    )
    records = [
        _arc_record(f"filedesc://{path.name}", "20050101000000", "text/plain", desc),
        _arc_record(
            "http://example.org/arc/a.html",
            "20050102030405",
            "text/html",
            b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n" + body,
        ),
        _arc_record(
            "http://example.org/arc/gone.html",
            "20050102030406",
            "text/html",
            b"HTTP/1.0 404 Not Found\r\nContent-Type: text/html\r\n\r\ngone",
        ),
    ]
    chunks = [gzip.compress(record, mtime=0) if packed else record for record in records]
    path.write_bytes(b"".join(chunks))
    return body, len(chunks[0])


def _wat_json(
    url: str,
    *,
    warc_type: str = "response",
    status: str | int = "200",
    html: dict[str, Any] | None = None,
) -> bytes:
    response: dict[str, Any] = {"Response-Message": {"Version": "HTTP/1.1", "Status": status}}
    if html is not None:
        response["HTML-Metadata"] = html
    document = {
        "Envelope": {
            "Format": "WARC",
            "WARC-Header-Metadata": {
                "WARC-Type": warc_type,
                "WARC-Target-URI": url,
                "WARC-Date": "2014-08-02T09:52:13Z",
                "WARC-Payload-Digest": "sha1:WATPAYLOADDIGEST",
            },
            "Payload-Metadata": {"HTTP-Response-Metadata": response},
        }
    }
    return json.dumps(document).encode()


def _write_wat(path: Path) -> int:
    """A WAT file; returns the offset of the one record that gives a row."""
    html = {
        "Head": {"Title": "  A   WAT\ntitle ", "Base": "http://example.net/base/"},
        "Links": [
            {"path": "A@/href", "url": "page2.html#frag", "text": "  Next \n page "},
            {"path": "IMG@/src", "url": "/img.png", "alt": "picture"},
            {"path": "A@/href", "url": "mailto:someone@example.net", "text": "mail"},
            {"path": "LINK@/href", "url": "/style.css", "rel": "stylesheet"},
            {"path": "A@/href", "url": "https://example.org/far", "text": None},
        ],
    }
    with open(path, "wb") as handle:
        writer = WARCWriter(handle, gzip=True)
        writer.write_record(writer.create_warcinfo_record(path.name, {"format": "WAT"}))

        def metadata(payload: bytes) -> None:
            writer.write_record(
                writer.create_warc_record(
                    "http://example.net/page",
                    "metadata",
                    payload=io.BytesIO(payload),
                    warc_content_type="application/json",
                )
            )

        offset = handle.tell()
        metadata(_wat_json("http://example.net/page", html=html))
        metadata(_wat_json("http://example.net/page", warc_type="request"))
        metadata(_wat_json("http://example.net/gone", status=404, html={"Head": {}}))
        metadata(_wat_json("http://example.net/file.pdf"))  # no HTML-Metadata
        metadata(b"{not json")
    return offset


def _read_rows(path: Path) -> list[dict[str, Any]]:
    con = duckdb.connect(":memory:")
    cursor = con.execute("SELECT * FROM read_parquet(?)", [[path.as_posix()]])
    names = [column[0] for column in cursor.description or ()]
    rows = [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]
    con.close()
    return rows


def _strings(value: Any) -> Iterator[str]:
    """Every string inside a value, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _sha1(name: str) -> str:
    return hashlib.sha1(name.encode("utf-8")).hexdigest()


def _run_files(out: Path, name: str) -> tuple[Path, Path]:
    digest = _sha1(name)
    return out / "rows" / f"{digest[:16]}.parquet", out / "done" / f"{digest}.done"


@pytest.fixture
def main_warc(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    path = tmp_path / "inputs" / "crawl-0001.warc.gz"
    path.parent.mkdir()
    return path, _write_main_warc(path)


# ------------------------------------------------------------------ WARC


def test_warc_html_responses_give_rows_and_the_rest_is_counted(
    main_warc: tuple[Path, dict[str, int]], tmp_path: Path
) -> None:
    path, offsets = main_warc
    rows = list(extract_file(path))
    assert [row["url"] for row in rows] == [PAGE_URL, XHTML_URL]
    for row in rows:
        assert tuple(row) == ROW_COLUMNS
        assert row["input_name"] == "crawl-0001.warc.gz"
        assert row["extractor_version"] == EXTRACTOR_VERSION

    page, xhtml = rows
    assert page["urlkey_guess"] == "com,example)/kites/index.html"
    assert page["timestamp"] == "20090501120000"
    assert page["input_offset"] == offsets["page"]
    assert page["title"] == "Kites of the old web"
    assert page["lang"] == "en"
    assert page["dateline"] is not None and page["dateline"].startswith("2008-12-24")
    assert page["date_basis"] == "dateline"
    assert page["digest"] == util.sha1_b32(PAGE)  # the header, without "sha1:"
    assert [
        (link["target_url"], link["anchor"]) for link in page["outlinks"]
    ] == EXPECTED_PAGE_LINKS
    assert page["outlinks"][0]["target_urlkey"] == "com,example)/docs/guide.html"

    assert xhtml["timestamp"] == "20100203040506"
    assert xhtml["input_offset"] == offsets["xhtml"]
    assert xhtml["title"] == "An XHTML page"
    assert xhtml["date_basis"] == "capture"
    # The XML declaration does not stop the link parse.
    assert xhtml["outlinks"] == [
        {"target_url": "http://example.com/next.xhtml",
         "target_urlkey": "com,example)/next.xhtml", "anchor": "Next"},
    ]  # fmt: skip

    out = tmp_path / "out"
    result = run([path], out)
    assert result == {
        "selected": 1,
        "done_before": 0,
        "processed": 1,
        "rows": 2,
        "skipped": {
            "not_response": 3,  # warcinfo, revisit, request
            "not_2xx": 1,
            "not_html": 1,
            "too_large": 1,
            "unreadable": 0,
        },
    }
    rows_file, marker = _run_files(out, path.name)
    assert XHTML_URL < PAGE_URL
    assert _read_rows(rows_file) == rows  # ordered by input_offset, not by url
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "input": "crawl-0001.warc.gz",
        "rows": 2,
        "skipped": result["skipped"],
        "extractor_version": EXTRACTOR_VERSION,
    }


def test_the_parquet_columns_are_the_row_columns(
    main_warc: tuple[Path, dict[str, int]], tmp_path: Path
) -> None:
    path, _ = main_warc
    run([path], tmp_path / "out")
    rows_file, _ = _run_files(tmp_path / "out", path.name)
    con = duckdb.connect(":memory:")
    described = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [[rows_file.as_posix()]])
    columns = {name: kind for name, kind, *_ in described.fetchall()}
    con.close()
    assert tuple(columns) == ROW_COLUMNS
    assert columns["input_offset"] == "BIGINT"
    assert (
        columns["outlinks"] == "STRUCT(target_url VARCHAR, target_urlkey VARCHAR, anchor VARCHAR)[]"
    )
    assert all(
        kind == "VARCHAR"
        for name, kind in columns.items()
        if name not in ("input_offset", "outlinks")
    )


def test_no_row_holds_page_text(main_warc: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    path, _ = main_warc
    assert MARKER.encode() in PAGE  # the marker is really in the page
    forbidden = {"text", "body", "content", "html", "payload", "snippet"}
    assert not forbidden & set(ROW_COLUMNS)
    out = tmp_path / "out"
    run([path], out)
    rows_file, marker = _run_files(out, path.name)
    rows = _read_rows(rows_file)
    assert rows
    for row in rows:
        for text in _strings(row):
            assert MARKER not in text
            assert "Zephyrine" not in text
    assert "Zephyrine" not in marker.read_text(encoding="utf-8")


def test_a_missing_payload_digest_is_computed(tmp_path: Path) -> None:
    path = tmp_path / "old.warc"
    with open(path, "wb") as handle:
        writer = _NoPayloadDigestWriter(handle, gzip=False)
        _response(writer, "http://example.com/old.html", b"<html><title>Old</title></html>")
    rows = list(extract_file(path))
    assert len(rows) == 1
    assert rows[0]["digest"] == util.sha1_b32(b"<html><title>Old</title></html>")
    assert rows[0]["input_offset"] == 0


def test_outlinks_are_capped_in_document_order(tmp_path: Path) -> None:
    links = "".join(
        f'<a href="http://example.com/l{i}">link {i}</a>\n' for i in range(MAX_OUTLINKS + 5)
    )
    body = f"<html><head><title>Many</title></head><body>{links}</body></html>".encode()
    path = tmp_path / "many.warc.gz"
    with open(path, "wb") as handle:
        _response(WARCWriter(handle, gzip=True), "http://example.com/many", body)
    (row,) = extract_file(path)
    assert len(row["outlinks"]) == MAX_OUTLINKS
    assert row["outlinks"][0]["target_url"] == "http://example.com/l0"
    assert row["outlinks"][-1]["target_url"] == f"http://example.com/l{MAX_OUTLINKS - 1}"
    assert row["outlinks"][-1]["anchor"] == f"link {MAX_OUTLINKS - 1}"


def test_a_page_that_does_not_parse_gives_a_row_without_outlinks(tmp_path: Path) -> None:
    body = b" \r\n\t "
    # The link parse really fails on this payload: lxml finds no document in it.
    with pytest.raises(lxml.etree.ParserError):
        lxml.html.document_fromstring(body.decode())
    path = tmp_path / "blank.warc.gz"
    with open(path, "wb") as handle:
        _response(WARCWriter(handle, gzip=True), "http://example.com/blank.html", body)
    (row,) = extract_file(path)
    assert row["url"] == "http://example.com/blank.html"
    assert row["outlinks"] == []
    assert row["digest"] == util.sha1_b32(body)


def test_a_broken_file_keeps_the_rows_before_the_break(tmp_path: Path) -> None:
    def record(url: str, body: bytes) -> bytes:
        buffer = io.BytesIO()
        _response(WARCWriter(buffer, gzip=True), url, body)
        return buffer.getvalue()

    one = record("http://example.com/one", b"<html><title>One</title></html>")
    two = record("http://example.com/two", b"<html><title>Two</title>" + b"x" * 5000)
    # Bytes that are no WARC record: the stream cannot be followed past them.
    broken = tmp_path / "broken.warc.gz"
    broken.write_bytes(one + gzip.compress(b"this is not a WARC record\r\n\r\n") + two)
    out = tmp_path / "out"
    result = run([broken], out)
    assert result["rows"] == 1
    assert result["skipped"]["unreadable"] == 1
    assert [row["url"] for row in _read_rows(_run_files(out, broken.name)[0])] == [
        "http://example.com/one"
    ]
    # A file cut off inside its last record ends at the last whole record (warcio reads
    # the cut gzip member as the end of the file).
    cut = tmp_path / "cut.warc.gz"
    cut.write_bytes(one + two[: len(two) // 2])
    assert [row["url"] for row in extract_file(cut)] == ["http://example.com/one"]


# ------------------------------------------------------------------ ARC and WAT


@pytest.mark.parametrize("packed", [False, True], ids=["arc", "arc.gz"])
def test_arc_records_count_as_responses(tmp_path: Path, packed: bool) -> None:
    path = tmp_path / ("old.arc.gz" if packed else "old.arc")
    body, offset = _write_arc(path, packed=packed)
    rows = list(extract_file(path))
    assert len(rows) == 1
    (row,) = rows
    assert row["url"] == "http://example.org/arc/a.html"
    assert row["timestamp"] == "20050102030405"
    assert row["digest"] == util.sha1_b32(body)
    assert row["title"] == "An ARC page"
    assert row["input_offset"] == offset
    assert row["outlinks"] == [
        {"target_url": "http://example.org/arc/b.html",
         "target_urlkey": "org,example)/arc/b.html", "anchor": "B"},
    ]  # fmt: skip
    result = run([path], tmp_path / "out")
    assert result["rows"] == 1
    assert result["skipped"]["not_2xx"] == 1
    assert result["skipped"]["not_response"] == 1  # the file header


def test_wat_records_give_title_and_links(tmp_path: Path) -> None:
    path = tmp_path / "crawl.warc.wat.gz"
    offset = _write_wat(path)
    rows = list(extract_file(path))
    assert rows == [
        {
            "url": "http://example.net/page",
            "urlkey_guess": "net,example)/page",
            "timestamp": "20140802095213",
            "digest": "WATPAYLOADDIGEST",
            "title": "A WAT title",
            "lang": None,
            "dateline": None,
            "date_basis": "capture",
            "outlinks": [
                {"target_url": "http://example.net/base/page2.html",
                 "target_urlkey": "net,example)/base/page2.html", "anchor": "Next page"},
                {"target_url": "https://example.org/far",
                 "target_urlkey": "org,example)/far", "anchor": ""},
            ],
            "input_name": "crawl.warc.wat.gz",
            "input_offset": offset,
            "extractor_version": EXTRACTOR_VERSION,
        }
    ]  # fmt: skip
    result = run([path], tmp_path / "out")
    assert result["skipped"] == {
        "not_response": 2,  # warcinfo, request
        "not_2xx": 1,
        "not_html": 1,
        "too_large": 0,
        "unreadable": 1,  # the payload that is not JSON
    }


def test_input_kind_reads_the_name() -> None:
    cases = {
        "a.warc": "warc",
        "a.warc.gz": "warc",
        "A.WARC.GZ": "warc",
        "a.arc": "arc",
        "a.arc.gz": "arc",
        "a.wat": "wat",
        "a.wat.gz": "wat",
        "CC-MAIN-1.warc.wat.gz": "wat",
    }
    for name, kind in cases.items():
        assert input_kind(name) == kind, name
        assert input_kind(Path("folder") / name) == kind
    for name in ("a.txt", "a.warc.bz2", "a.cdx.gz", "warc", "a.gz", ""):
        with pytest.raises(ValueError):
            input_kind(name)


# ------------------------------------------------------------------ local only


def test_remote_inputs_are_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    for remote in (
        "http://example.com/a.warc.gz",
        "https://example.org/b.arc",
        "s3://bucket/c.wat",
    ):
        with pytest.raises(ValueError, match="remote inputs are refused"):
            extract_file(remote)  # at once, not on the first read
        with pytest.raises(ValueError, match="remote inputs are refused"):
            input_kind(remote)
        with pytest.raises(ValueError, match="remote inputs are refused"):
            run([tmp_path / "local.warc.gz", remote], out)
    with pytest.raises(ValueError, match="remote inputs are refused"):
        run([tmp_path / "local.warc.gz"], "http://example.com/out")
    assert not out.exists()

    listing = tmp_path / "inputs.txt"
    listing.write_text("# inputs\n\nhttps://example.com/crawl.warc.gz\n", encoding="utf-8")
    assert main(["--inputs", str(listing), "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert "remote inputs are refused" in captured.err
    assert captured.out == ""
    assert main(["--inputs", "http://example.com/list.txt", "--out", str(out)]) == 2
    assert "remote inputs are refused" in capsys.readouterr().err
    assert not out.exists()


def test_run_checks_its_arguments(main_warc: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    path, _ = main_warc
    out = tmp_path / "out"
    twin = tmp_path / "elsewhere" / path.name
    twin.parent.mkdir()
    twin.write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match="basename"):
        run([path, twin], out)
    for shard in ((1, 1), (0, 0), (-1, 2), (0, True), [0, 1], (0, 1, 2), ("0", "1")):
        with pytest.raises(ValueError, match="shard"):
            run([path], out, shard=shard)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="flush_rows"):
        run([path], out, flush_rows=0)
    with pytest.raises(ValueError):
        run([tmp_path / "notes.txt"], out)
    with pytest.raises(ValueError, match="not a file"):
        run([tmp_path / "absent.warc.gz"], out)
    with pytest.raises(ValueError, match="list of paths"):
        run(str(path), out)  # type: ignore[arg-type]
    assert not out.exists()


# ------------------------------------------------------------------ reruns and shards


def test_a_rerun_skips_done_inputs(main_warc: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    path, _ = main_warc
    out = tmp_path / "out"
    first = run([path], out)
    assert (first["processed"], first["done_before"]) == (1, 0)
    rows_file, marker = _run_files(out, path.name)
    rows_file.unlink()  # a rerun that redid the input would write it again
    second = run([path], out)
    assert second == {
        "selected": 1,
        "done_before": 1,
        "processed": 0,
        "rows": 0,
        "skipped": dict.fromkeys(SKIP_REASONS, 0),
    }
    assert not rows_file.exists()
    marker.unlink()
    third = run([path], out)
    assert (third["processed"], third["rows"]) == (1, 2)
    assert rows_file.exists()


def test_output_is_byte_identical_on_a_rerun(
    main_warc: tuple[Path, dict[str, int]], tmp_path: Path
) -> None:
    path, _ = main_warc
    out = tmp_path / "out"
    run([path], out)
    rows_file, marker = _run_files(out, path.name)
    first_rows, first_marker = rows_file.read_bytes(), marker.read_bytes()
    for done in (out / "done").iterdir():
        done.unlink()
    assert run([path], out)["processed"] == 1
    assert rows_file.read_bytes() == first_rows
    assert marker.read_bytes() == first_marker
    # Flushing every row to the staging file changes nothing in the output.
    other = tmp_path / "other"
    run([path], other, flush_rows=1)
    assert _run_files(other, path.name)[0].read_bytes() == first_rows


def test_the_shard_split_is_deterministic_and_complete(tmp_path: Path) -> None:
    names = [f"crawl-{i:03d}.warc.gz" for i in range(40)]
    for n in range(1, 6):
        shards = [shard_of(name, n) for name in names]
        assert shards == [shard_of(name, n) for name in names]
        assert shards == [int(_sha1(name), 16) % n for name in names]
        assert all(0 <= shard < n for shard in shards)
    assert len({shard_of(name, 4) for name in names}) == 4  # 40 names reach every shard
    for bad in (0, -1, True, 1.0):
        with pytest.raises(ValueError):
            shard_of("a.warc.gz", bad)  # type: ignore[arg-type]

    inputs = []
    for i in range(9):
        path = tmp_path / "in" / f"part-{i}.warc.gz"
        path.parent.mkdir(exist_ok=True)
        with open(path, "wb") as handle:
            body = f"<html><title>Part {i}</title></html>".encode()
            _response(WARCWriter(handle, gzip=True), f"http://example.com/part{i}", body)
        inputs.append(path)
    out = tmp_path / "out"
    seen: list[str] = []
    for i in range(3):
        result = run(inputs, out, shard=(i, 3))
        mine = [path.name for path in inputs if shard_of(path.name, 3) == i]
        assert result["selected"] == result["processed"] == len(mine)
        for name in mine:
            assert json.loads(_run_files(out, name)[1].read_text(encoding="utf-8"))["input"] == name
        seen.extend(mine)
    assert sorted(seen) == sorted(path.name for path in inputs)
    assert len(list((out / "rows").iterdir())) == 9
    assert len(list((out / "done").iterdir())) == 9


# ------------------------------------------------------------------ the command line


def test_main_reads_a_list_of_inputs(
    main_warc: tuple[Path, dict[str, int]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, _ = main_warc
    arc = tmp_path / "inputs" / "old.arc"
    _write_arc(arc, packed=False)
    listing = tmp_path / "inputs.txt"
    listing.write_text(f"# the crawl\n\n{path}\n   \n# {arc}\n{arc}\n", encoding="utf-8")
    out = tmp_path / "out"
    assert main(["--inputs", str(listing), "--out", str(out), "--shard", "0/1"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["selected"] == printed["processed"] == 2
    assert printed["rows"] == 3

    assert main(["--inputs", str(listing), "--out", str(out), "--shard", "1/1"]) == 2
    assert "shard" in capsys.readouterr().err
    assert main(["--inputs", str(listing), "--out", str(out), "--shard", "half"]) == 2
    assert main(["--inputs", str(tmp_path / "absent.txt"), "--out", str(out)]) == 2
    assert main(["--out", str(out)]) == 2  # a usage error
    assert main(["--help"]) == 0


class _NoSocket:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("the extract job must not open a socket")


def test_no_socket_is_opened(
    monkeypatch: pytest.MonkeyPatch,
    main_warc: tuple[Path, dict[str, int]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(socket, "socket", _NoSocket)
    with pytest.raises(AssertionError):
        socket.socket()
    path, _ = main_warc
    wat = tmp_path / "inputs" / "crawl.wat.gz"
    _write_wat(wat)
    listing = tmp_path / "inputs.txt"
    listing.write_text(f"{path}\n{wat}\n", encoding="utf-8")
    assert main(["--inputs", str(listing), "--out", str(tmp_path / "out")]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["rows"] == 3


def test_extract_job_constants() -> None:
    assert extract_job.SKIP_REASONS == (
        "not_response", "not_2xx", "not_html", "too_large", "unreadable",
    )  # fmt: skip
    assert len(ROW_COLUMNS) == len(set(ROW_COLUMNS)) == 12
    assert set(extract_job.__all__) >= {"EXTRACTOR_VERSION", "extract_file", "run", "main"}
